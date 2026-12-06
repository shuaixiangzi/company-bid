// Run after npm run build. Set BROWSER_PLAYWRIGHT if Playwright is installed separately.
// BROWSER_DIST can point to an isolated build. Set BROWSER_ROOT to save preview screenshots.
const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const { once } = require('node:events');
const fs = require('node:fs/promises');
const { createServer } = require('node:http');
const path = require('node:path');
const { chromium } = require(process.env.BROWSER_PLAYWRIGHT || 'playwright');

const dist = process.env.BROWSER_DIST || path.join(__dirname, '../dist');
const root = process.env.BROWSER_ROOT;
const threadId = 'e'.repeat(32);
const materialId = '0123456789abcdef'.repeat(2);
const officeId = 'f'.repeat(32);
const threadApp = `/app/company/assistant/${threadId}`;
const threads = '/company/assistant/chat/threads';
const materialPath = `/company/materials/${materialId}`;
const officePath = `/company/materials/${officeId}`;
const filePath = `${materialPath}/file`;
const fileUrl = version => `${filePath}?version=${version}`;
const officeUrl = `${officePath}/file?version=1`;
const v1 = fileUrl(1);
const v2 = fileUrl(2);
const now = '2026-12-04T08:00:00Z';
const thread = {
  thread_id: threadId, title: '历史对话原件核对', status: 'idle', selected_count: 0, created_at: now, updated_at: now,
};
const user = { user_id: 'd'.repeat(32), username: '测试成员', role: 'member' };
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAGAAAAA8AQAAAACxr4IZAAAA2UlEQVR42q2SwW0DIRBFH2glONLBbiUWpaSQSLGUQryF+GBRRY5LBxyxhJgcMqslB0txkjnxxOcPfMYIR1meB+qxnL/tTObwXn9j/QDKCB8jXIG7aDm5WAC5gXiV9RfoQaEVaItCrVCjQnmFclbIJ8j7DdIMCe3jyps4+eoj3t/Eq6yHaetBoS22tEWhRlNrVINN5H0TNchwyvtLE8wJlTmR4lQmHrxXWQ8wBYW2gF0VagQTFcp5CDGPiaYj37u4PbmLRfwgM2E8s44Q/+lPfw6TmAfzZv46yp8v32fNPmP85QAAAABJRU5ErkJggg==', 'base64');

function samplePdf() {
  const drawing = '0.25 0.5 0.75 rg 35 30 120 50 re f\n';
  const objects = [
    '<< /Type /Catalog /Pages 2 0 R >>',
    '<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 120] /Resources << >> /Contents 4 0 R >>',
    `<< /Length ${drawing.length} >>\nstream\n${drawing}endstream`,
  ];
  let content = '%PDF-1.4\n';
  const offsets = [];
  for (const [index, object] of objects.entries()) {
    offsets.push(content.length);
    content += `${index + 1} 0 obj\n${object}\nendobj\n`;
  }
  const xref = content.length;
  content += 'xref\n0 5\n0000000000 65535 f \n';
  for (const offset of offsets) content += `${String(offset).padStart(10, '0')} 00000 n \n`;
  return Buffer.from(content + `trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`);
}

const pdf = samplePdf();
const pdfViewerOrigin = 'chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai';

function material(id, version, name, format, mediaType, bytes) {
  return {
    material_id: id, version, name, format, media_type: mediaType, filename: `proof-v${version}.${format}`,
    size_bytes: bytes.length, sha256: createHash('sha256').update(bytes).digest('hex'),
    category: 'qualification_certificate', status: 'active', tags: [], valid_from: null, valid_through: null,
    group_key: null, group_title: null, structured_facts: {}, selection: null, created_at: now,
    ingest_status: null, ingest_id: null, ingest_error_code: null, verification_status: 'unreviewed',
  };
}

const imageMaterial = material(materialId, 1, '历史扫描证明', 'png', 'image/png', png);
const pdfMaterial = material(materialId, 2, '新版证明文件', 'pdf', 'application/pdf', pdf);
const officeMaterial = material(officeId, 1, '可编辑证明', 'docx', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document', Buffer.from('Synthetic Office fixture metadata'));
const externalUrl = `https://example.invalid${v1}`;
const otherUrl = '/company/assistant/chat/threads/reference/file?version=1';
const contents = [
  `扫描件入口为 \`${v1}\`。`,
  `| 证据 | 原件 |\n| --- | --- |\n| 历史扫描件 | \`${v1}\` |`,
  `现在可以查看 ${v2}。`,
  `[可归档 PDF](${v2})`,
  `[站外资料](${externalUrl})。\n\n外站完整地址 ${externalUrl}。\n\n另有 ${otherUrl}。`,
  `[已不存在的资料版本](${fileUrl(3)})`,
  `[可编辑证明](${officeUrl})`,
];
const messages = contents.map((content, index) => ({
  message_id: String(index + 1).repeat(32), seq: index + 1, role: 'assistant', content,
  attachments: [], tool_steps: [], cards: [], turn_status: 'completed', created_at: now,
}));

function json(response, value) {
  response.writeHead(200, { 'content-type': 'application/json' }).end(JSON.stringify(value));
}

async function serve(request, response) {
  const url = new URL(request.url, 'http://127.0.0.1');
  if (request.method !== 'GET') return response.writeHead(405).end();
  if (url.pathname === '/auth/me') return json(response, user);
  if (url.pathname === threads) return json(response, { threads: [thread] });
  if (url.pathname === `${threads}/${threadId}`) {
    return json(response, { thread, messages, state: { selected_group_keys: [] }, event_cursor: 0 });
  }
  if (url.pathname === `${threads}/${threadId}/events`) {
    response.writeHead(200, { 'content-type': 'text/event-stream' }).write(': connected\n\n');
    return;
  }
  if (url.pathname === materialPath) return json(response, { ...pdfMaterial, versions: [pdfMaterial, imageMaterial] });
  if (url.pathname === officePath) return json(response, { ...officeMaterial, versions: [officeMaterial] });
  if (url.pathname === filePath) {
    const version = url.searchParams.get('version');
    if (!['1', '2', null].includes(version)) return response.writeHead(404).end();
    const [entry, bytes] = version === '1' ? [imageMaterial, png] : [pdfMaterial, pdf];
    const disposition = url.searchParams.get('download') === '1' ? 'attachment' : 'inline';
    return response.writeHead(200, {
      'content-type': entry.media_type, 'content-disposition': `${disposition}; filename="${entry.filename}"`,
      'content-length': bytes.length, 'x-content-type-options': 'nosniff',
    }).end(bytes);
  }
  if (url.pathname === threadApp || url.pathname.startsWith('/app/assets/')) {
    const filename = url.pathname === threadApp ? 'index.html' : path.join('assets', path.basename(url.pathname));
    const type = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css' }[path.extname(filename)];
    const bytes = await fs.readFile(path.join(dist, filename));
    return response.writeHead(200, { 'content-type': type || 'application/octet-stream' }).end(bytes);
  }
  return response.writeHead(404).end();
}

async function main() {
  await fs.access(path.join(dist, 'index.html'));
  if (root) await fs.mkdir(root, { recursive: true });
  const fileRequests = [];
  const materialRequests = [];
  const fixtureErrors = [];
  const server = createServer((request, response) => {
    if (request.url.startsWith(materialPath) || request.url.startsWith(officePath)) materialRequests.push(request.url);
    if (request.url.startsWith(filePath)) fileRequests.push(request.url);
    serve(request, response).catch(error => {
      fixtureErrors.push(error.message);
      response.writeHead(500).end();
    });
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const base = `http://127.0.0.1:${server.address().port}`;
  let browser;
  try {
    browser = await chromium.launch({ channel: 'chromium' });
    const context = await browser.newContext({
      viewport: { width: 1280, height: 900 }, acceptDownloads: true,
      permissions: ['clipboard-read', 'clipboard-write'],
    });
    await context.route('**/*', route => {
      const url = route.request().url();
      // The PDF viewer uses bundled Chromium resources; all external HTTP is blocked.
      if (new URL(url).origin === base || url.startsWith('chrome://resources/') || url.startsWith(`${pdfViewerOrigin}/`)) {
        return route.continue();
      }
      return route.abort();
    });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    page.setDefaultTimeout(10000);
    const threadUrl = base + threadApp;
    await page.goto(threadUrl);
    const message = index => page.getByTestId('assistant-message-assistant').nth(index);
    const previewLink = scope => scope.getByRole('link', { name: /预览原件/ });
    const dialog = page.getByRole('dialog', { name: '原件预览' });

    async function open(link, version) {
      await link.waitFor();
      assert.equal(await link.evaluate(anchor => anchor.href), base + fileUrl(version));
      await link.click();
      await dialog.waitFor();
      assert.equal(page.url(), threadUrl);
      assert.equal(context.pages().length, 1);
      const downloadLink = dialog.getByRole('link', { name: '下载原件' });
      const downloadUrl = new URL(await downloadLink.getAttribute('href'), base);
      assert.equal(downloadUrl.origin + downloadUrl.pathname, base + filePath);
      assert.equal(downloadUrl.searchParams.get('version'), String(version));
      assert.equal(downloadUrl.searchParams.get('download'), '1');
      return downloadLink;
    }

    async function checkImage() {
      const image = dialog.getByRole('img', { name: imageMaterial.name });
      await image.waitFor();
      assert.equal(await image.evaluate(img => img.src), base + v1);
      assert.deepEqual(await image.evaluate(async img => {
        await img.decode();
        return [img.naturalWidth, img.naturalHeight];
      }), [96, 60]);
    }

    async function checkPdf(link) {
      const response = page.waitForResponse(value => value.url() === base + v2 && value.status() === 200);
      await open(link, 2);
      const frame = dialog.locator('iframe');
      await frame.waitFor();
      assert.equal(await frame.evaluate(node => node.src), base + v2);
      const original = await response;
      assert.equal(original.headers()['content-type'], 'application/pdf');
    }

    async function close() {
      await page.keyboard.press('Escape');
      await dialog.waitFor({ state: 'hidden' });
    }

    async function download(link, fixture, bytes) {
      const pending = page.waitForEvent('download');
      await link.click();
      const saved = await pending;
      assert.equal(saved.suggestedFilename(), fixture.filename);
      assert.deepEqual(await fs.readFile(await saved.path()), bytes);
    }

    const inline = previewLink(message(0));
    await open(inline, 1);
    await checkImage();
    if (root) await page.screenshot({ path: path.join(root, 'history-image-preview.png'), animations: 'disabled' });
    await close();
    await open(previewLink(message(1).getByRole('cell', { name: /预览原件/ })), 1);
    await checkImage();
    await close();
    console.log('PASS historical backticked URLs in prose and table render the original image with a versioned download URL');

    await checkPdf(previewLink(message(2)));
    await close();
    const nativeViewer = page.waitForEvent('framenavigated', frame => frame.url() === `${pdfViewerOrigin}/index.html`);
    await checkPdf(message(3).getByRole('link', { name: '可归档 PDF' }));
    const thumbnail = (await nativeViewer).locator('viewer-thumbnail canvas');
    await thumbnail.waitFor();
    const [fill, margin] = await thumbnail.evaluate(canvas => {
      const context = canvas.getContext('2d');
      const pixel = (x, y) => Array.from(context.getImageData(x, y, 1, 1).data);
      return [pixel(canvas.width / 2, canvas.height / 2), pixel(2, 2)];
    });
    assert.ok(fill.every((channel, index) => Math.abs(channel - [64, 128, 191, 255][index]) <= 2), `unexpected PDF rectangle: ${fill}`);
    assert.deepEqual(margin, [255, 255, 255, 255]);
    await download(dialog.getByRole('link', { name: '下载原件' }), pdfMaterial, pdf);
    if (root) await page.screenshot({ path: path.join(root, 'history-pdf-preview.png'), animations: 'disabled' });
    await close();
    await open(inline, 1);
    await checkImage();
    await close();
    console.log('PASS bare text and Markdown links load PDF v2, the native viewer paints the fixture rectangle, and the download matches');

    await message(0).getByRole('button', { name: /复制|copy/i }).click();
    assert.equal(await page.evaluate(() => navigator.clipboard.readText()), contents[0]);
    assert.equal(await inline.evaluate(anchor => anchor.href), base + v1);
    const newTab = context.waitForEvent('page');
    await inline.click({ modifiers: [process.platform === 'darwin' ? 'Meta' : 'Control'] });
    const originalTab = await newTab;
    await originalTab.waitForURL(base + v1);
    assert.equal(await dialog.count(), 0);
    await originalTab.close();
    console.log('PASS reply copy preserves original Markdown and Ctrl-click opens the full versioned URL');

    const external = message(4).getByRole('link', { name: '站外资料' });
    assert.equal(await external.getAttribute('href'), externalUrl);
    const previousMaterialRequests = materialRequests.length;
    await message(4).getByText(`外站完整地址 ${externalUrl}。`, { exact: true }).waitFor();
    await message(4).getByText(otherUrl, { exact: false }).click();
    assert.equal(await previewLink(message(4)).count(), 0);
    const externalTab = context.waitForEvent('page');
    await external.click();
    await (await externalTab).close();
    assert.equal(await dialog.count(), 0);
    assert.equal(materialRequests.length, previousMaterialRequests);
    console.log('PASS foreign-host lookalike and non-material path remain outside the internal preview');

    const requestsBeforeMissing = fileRequests.length;
    const unavailable = message(5).getByRole('link', { name: '已不存在的资料版本' });
    assert.equal(await unavailable.evaluate(anchor => anchor.href), base + fileUrl(3));
    await unavailable.click();
    await dialog.getByRole('alert').filter({ hasText: /找不到.*版本 v3/ }).waitFor();
    assert.equal(await dialog.getByRole('link', { name: '下载原件' }).count(), 0);
    assert.deepEqual(fileRequests.slice(requestsBeforeMissing), []);
    assert.ok(fileRequests.every(request => ['1', '2'].includes(new URL(request, base).searchParams.get('version'))));
    await close();
    console.log('PASS missing historical version reports an error without opening the latest file');

    await message(6).getByRole('link', { name: '可编辑证明' }).click();
    await dialog.getByText('当前格式请下载原件后查看。').waitFor();
    assert.equal(page.url(), threadUrl);
    assert.equal(await dialog.locator('iframe, img').count(), 0);
    assert.equal(await dialog.getByRole('link', { name: '下载原件' }).evaluate(anchor => anchor.href), `${base}${officeUrl}&download=1`);
    assert.ok(!materialRequests.includes(officeUrl));
    assert.deepEqual(errors, []);
    assert.deepEqual(fixtureErrors, []);
    console.log('PASS Office format prompts for a versioned download without requesting an inline preview');
  } finally {
    if (browser) await browser.close();
    server.close();
  }
}

main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
