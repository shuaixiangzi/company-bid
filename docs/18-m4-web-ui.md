# M4 最小可用 Web 界面与超管调试工作台

M4 为固定单公司 2～3 名同事与超级管理员提供简洁的同源 Vue 3 前端界面，直接复用 M2/M3 的 FastAPI 会话 Cookie、项目归属隔离、幂等命令与独立 Worker 底座，**不新增在线 Word 编辑器、不引入逐章审批、不弱化同源与权限约束**。

## 架构与托管方式

- 前端源码位于 `frontend/`（Vue 3.4 + TypeScript 5.4 + Vue Router 4 + Vite 4.5，兼容本机 Node 16.20+）。
- 生产构建输出至 `frontend/dist/`，由 `src/company_bid/platform/web.py` 挂载在 FastAPI 的 `/app` 路径下（`GET /` 自动 `302` 重定向至 `/app/projects`），与所有 REST API（`/auth/*`、`/company/*`、`/projects/*`）路径彻底隔离、零冲突。
- 静态资源响应显式绑定安全 MIME 类型，满足全站 `X-Content-Type-Options: nosniff`、`SameSite=Strict` 与 `_origin_allowed` 同源检查；缺失资源返回 `404`，路径穿越探测受 `Path.resolve()` 与 `is_relative_to()` 边界保护。
- 开发模式可通过 `npm run dev` 在 `127.0.0.1:5173` 启动 Vite 热更新代理，自动转发至 `127.0.0.1:8000`。

## 四个核心页面与路由

| 页面 | 路由 | 权限与核心能力 |
| --- | --- | --- |
| 登录页 | `/app/login` | HttpOnly Cookie 登录、明确中文错误提示与登录回跳 |
| **1. 公司资料管理** | `/app/company` | 固定单公司 12 项基础档案（修订号与来源留痕）；公共资料库分类/状态筛选、有效期与临期预警、原件上传、版本历史、上传新版本、触发异步解析/OCR 与候选字段查看。超管可读写，成员只读摘要。 |
| **2. 项目列表与新建** | `/app/projects`、`/app/projects/:projectId` | 成员仅见本人项目，超管可见全部（他人项目只读）。支持新建/重命名/删除空项目；双区拖拽上传招标原件与项目私有补充资料（含实时中文安全拒收指引）；可选勾选“写标前核对项目信息”；带 `Idempotency-Key` 防连点发起制作；不可变历史版本列表。 |
| **3. 项目进度与结果** | `/app/projects/:projectId/runs/:runId` | N0～N6 七节点进度条、复用标识、已用时与全局并发槽位等待原因自动轮询（刷新/关闭浏览器不丢状态）；N3 写标前暂停自动展开精简核对表单（支持上传私有社保图或一键跳过派生子版本）；完成后突出展示 **L1 经办必办总览** 与三份正式 Word 一键下载（附 SHA-256 校验值）；支持取消、断点续跑与从指定节点派生重跑。 |
| **4. 超管调试工作台** | `/app/debug`、`/app/debug/:projectId/:runId` | 仅 `superadmin` 可见与进入（成员访问自动重定向）。查看全平台项目的节点检查点与复用谱系、Unit 级尝试明细、Worker Fencing Token 领取历史、外部模型/OCR 调用与费用账本、受控诊断产物下载与内存 JSON 只读预览；本人项目可执行 `step`/`resume`/`rerun`/`repair`/`cancel`；支持同项目 **两版本差异对比**（三份 Word SHA-256 逐字节对比、N0～N6 节点输出哈希对比与 L1 待补 M 编号增减对比）。 |

## 构建与本地启动

```powershell
# 1. 安装前端依赖并构建生产包（输出至 frontend/dist）
cd frontend
npm install
npm run build

# 2. 启动 M2/M3 后端（自动挂载 frontend/dist 至 /app）与独立 Worker
python -m company_bid.platform.admin serve --host 127.0.0.1 --port 8000 --plaintext-http
python -m company_bid.platform.worker
```

访问 `http://127.0.0.1:8000/` 即可进入工作台。如需指定自定义前端目录，可设置环境变量 `COMPANY_BID_M4_WEB_DIST`。

## M4 验收实测记录

1. **前端构建与类型检查**：`npm run build`（`vue-tsc --noEmit && vite build`）零错误通过（产物 `dist/assets/index-*.js` gzip ~75 KB、`*.css` gzip ~4.2 KB）。
2. **自动化接口与 PostgreSQL 回归**：在独立原生 PostgreSQL 18.7 下运行 `pytest tests/test_m4_web.py tests/test_m2_platform.py -q`，**13 项通过、0 跳过**（覆盖 `/app` 深度链接刷新、MIME 校验、缺失资源 404、路径穿越拦截、REST 路由隔离及 M2 全部恢复与安全矩阵）。
3. **真实浏览器端到端全流程验收**（独立 PostgreSQL `company_bid_m2_test_m4_e2e` + 独立回环服务 `127.0.0.1:18741` + 独立离线 Worker，**外部真实模型与 OCR 费用 $0**）：
   - **权限与隔离**：`admin`（超管）正常维护公司档案（v0→v1）与上传/解析公共执照；`alice`（成员）侧边栏隐藏调试台、访问 `/app/debug` 被重定向、项目列表看不到 `bob` 项目、直连 `bob` 项目 URL 返回 404 隔离拦截、`/app/company` 只读；`admin` 在调试台查看 `alice` 项目显示“成员项目 · 仅只读审计”且无越权写按钮。
   - **安全上传门禁**：上传 `bad-archive.zip` 实时返回 HTTP 422 中文拦截提示；上传 `sample-tender-merged.docx` 正常入库冻结。
   - **按钮连点幂等与刷新不丢状态**：勾选“写标前核对”并快速连点“开始制作标书”仅创建 1 条运行记录；N3 暂停后与 N6 完成后分别刷新浏览器，写标前表单、复用状态、L1 经办总览与三份 Word 下载卡片完整保留。
   - **不可变双版本对比**：从 N4 派生重跑后，两版子运行均成功发布三份 Word；超管调试台 `两版本差异对比` 清晰展示三份 Word 的各自 SHA-256、体积、独立下载链接与 N0～N6 检查点输出对比，桌面端 1280×860 布局整洁，**0 个 JS 控制台报错**。

本阶段外部模型与 OCR 真实调用为 **0 次**，新增费用 **$0**，历史直连累计费用保护仍为 **$8.48311548 / $10.00**（余额 **$1.51688452**）。
