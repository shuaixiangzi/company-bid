// Exercise the built workbench without starting a service or submitting a run.
const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium } = require(process.env.BROWSER_PLAYWRIGHT || 'playwright');

const dist = path.resolve(__dirname, '../dist');
const origin = 'http://127.0.0.1:19385';
const active = '2026-12-05T09:10:00Z';
const projects = [
  { name: '未上传' },
  { name: 'PDF 原件', has_tender_input: true, main_tender_format: 'pdf' },
  { name: 'DOCX 原件', has_tender_input: true, main_tender_format: 'docx' },
  { name: '混合原件', has_tender_input: true },
  { name: '制作中项目', latest_run_id: 'working', latest_run_status: 'running' },
  { name: '历史交付', latest_run_id: 'failed', latest_run_status: 'failed', latest_published_run_id: 'old', has_published_release: true },
  { name: '首次制作失败', latest_run_id: 'preflight', latest_run_status: 'failed' },
  { name: '仅上传 XLSX', has_tender_input: true, has_main_tender_input: false, main_tender_format: null },
].map((project, i) => ({ project_id: String(i), owner_user_id: 'owner', revision: 1,
  updated_at: '2020-01-01T00:00:00Z', last_active_at: active, ...project }));
const counts = { tender_pages_total: 110, ocr_total: 37, ocr_done: 10, ocr_cache_hits: 0,
  tender_pages_read: 0, company_searches: 0, bid_chapters: 0, issues_chapters: 0, draft_edits: 0,
  guardrail_passes: 0, guardrail_blocks: 1, publish_tool_errors: 2, model_calls: 3, tool_calls: 5 };

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.BROWSER_EXECUTABLE });
  try {
    const page = await browser.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/*', async route => {
      const { origin: requested, pathname } = new URL(route.request().url());
      assert.equal(requested, origin);
      assert.equal(route.request().method(), 'GET');
      if (pathname.startsWith('/app/')) {
        const file = pathname.startsWith('/app/assets/') ? pathname.slice(5) : 'index.html';
        return route.fulfill({ path: path.join(dist, file) });
      }
      if (pathname === '/auth/me') return route.fulfill({ json: { user_id: 'owner', username: '经办', role: 'member' } });
      if (pathname === '/projects') return route.fulfill({ json: projects });
      if (pathname === '/projects/5') return route.fulfill({ json: projects[5] });
      if (pathname === '/projects/6') return route.fulfill({ json: projects[6] });
      if (pathname === '/projects/6/runs/preflight') return route.fulfill({ json: {
        project_id: '6', run_id: 'preflight', status: 'failed', pipeline: 'semi_finished_agent', backend: 'deepseek',
        nodes: [], error_code: 'SEMI_FINISHED_REFRESH_PREFLIGHT_FAILED', updated_at: active,
        semi_finished_progress: { stage: 1, stage_name: '制作前检查', detail: 'WPS 检查失败',
          counts: Object.fromEntries(Object.keys(counts).map(key => [key, 0])),
          recent_events: [], refresh_error_reason: 'wps_com_elevated_hkcu_blocked' },
        semi_finished_costs: { model_settled_usd: '0', ocr_billed_pages: 0, ocr_estimated_cny: '0',
          ocr_reserved_usd: '0', ocr_unconfirmed_calls: 0 },
      } });
      if (pathname === '/projects/5/runs/failed') return route.fulfill({ json: {
        project_id: '5', run_id: 'failed', status: 'failed', pipeline: 'semi_finished_agent', backend: 'deepseek',
        nodes: [], execution_seconds: 32, error_code: 'MATERIAL_OCR_TABLE_INVALID', updated_at: active,
        semi_finished_progress: { stage: 1, stage_name: '解析招标要求', detail: '扫描识别停止',
          counts, recent_events: [], ocr_source_title: '附件一.pdf', ocr_page: 10 },
        semi_finished_costs: { model_settled_usd: '0.031', ocr_billed_pages: 3, ocr_estimated_cny: '0.45',
          ocr_reserved_usd: '0.08', ocr_unconfirmed_calls: 1 },
      } });
      return route.fulfill({ status: 404, json: { error: 'no_fixture' } });
    });
    await page.goto(origin + '/app/projects');
    await page.getByRole('columnheader', { name: '最近活动' }).waitFor();
    const rows = page.locator('tbody tr');
    for (const [i, badge] of ['待上传招标原件', '已上传 · 待开始制作', '已上传 · 待开始制作', '已上传 · 待选择主件'].entries()) {
      await rows.nth(i).getByText(badge, { exact: true }).waitFor();
    }
    await rows.nth(7).getByText('待上传 PDF/DOCX 主件', { exact: true }).waitFor();
    await rows.nth(4).getByRole('link', { name: '查看制作进度' }).waitFor();
    assert.equal(await rows.nth(4).getByRole('link', { name: '最新交付' }).count(), 0);
    assert.equal(await rows.nth(6).getByRole('link', { name: '最新交付' }).count(), 0);
    assert.match(await rows.nth(5).getByRole('link', { name: '最新交付' }).getAttribute('href'), /\/old$/);
    await rows.nth(5).getByRole('link', { name: '查看失败详情' }).click();
    const banner = page.locator('.banner-danger');
    await banner.getByText(/US\$ 0\.031/).waitFor();
    assert.match(await banner.innerText(), /OCR 已确认 3 页，估算 ¥0\.45 · 美元预留 US\$ 0\.08/);
    assert.match(await banner.innerText(), /另有 1 次请求费用待核/);
    assert.match(await banner.innerText(), /附件一.pdf.*物理第 10 页/);
    await page.getByText(/已记录护栏退回 1 轮 · 装配异常 2 次/).waitFor();
    await page.goBack();
    await rows.nth(6).getByRole('link', { name: '查看失败详情' }).click();
    await banner.getByText(/请用安装 WPS 的账号，在普通权限 PowerShell 中重启服务/).waitFor();
    assert.match(await banner.innerText(), /已结算估算）US\$ 0/);
    assert.deepEqual(errors, []);
    console.log('Workbench statuses, delivery links, failed OCR fees and progress verified.');
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
