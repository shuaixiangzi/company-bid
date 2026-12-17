# Windows 独立 WPS 刷域轻节点部署说明（`192.168.1.91`）

本服务部署在内网常开 Windows 服务器（与内网 OCR 同机 `192.168.1.91`，监听 TCP `18766`，与原 OCR 的 `9000` 端口不冲突），为 Linux 主服（`192.168.10.97`）提供真 WPS Writer COM 自动更新目录/页码与实页 PDF 导出能力。

## 特点
- **零外部依赖**：仅需 Python 3.10+ 与已激活的 WPS Writer，无需联网 `pip install`，无需 PostgreSQL / Node / Docker。
- **单队列串行锁**：多人同时生成标书或做终稿体检时自动排队串行刷域，避免 `WPS_INSTANCE_BUSY`。
- **局域网 Token 鉴权**：通过 `X-WPS-Token` 与 Linux 侧共享令牌校验，并在 Windows 防火墙仅放行 Linux 主服 IP（`192.168.10.97`）。

## 5 分钟部署步骤

1. 将离线发布包中的 `wps-node/`（含 `wps_refresh_server.py`、`wps_export.ps1`、`start-wps-node.ps1`、`install-startup-task.ps1`、`.env.example`、`README.md`）拷到 Windows 服务器 `192.168.1.91` 的固定短路径，例如 `C:\CompanyBidWpsNode`。
2. 复制 `.env.example` 为 `.env`，将 `WPS_NODE_TOKEN` 改为与 Linux 主服 `/home/docker/app/bid-2/.env` 中的 `COMPANY_BID_WPS_REMOTE_TOKEN` 完全一致。
3. **用安装了 WPS 的普通账号打开普通权限 PowerShell（不要“以管理员身份运行”）**，先手动启动测试（带 `-ExecutionPolicy Bypass` 避免未签名脚本被拦）：
   ```powershell
   cd C:\CompanyBidWpsNode
   powershell -NoProfile -ExecutionPolicy Bypass -File .\start-wps-node.ps1
   ```
   > 若该机 Python 装在 Conda/独立虚拟环境中且不在系统 `PATH`，可显式指定：
   > `powershell -NoProfile -ExecutionPolicy Bypass -File .\start-wps-node.ps1 -PythonExe "D:\path\to\python.exe"`
4. 先在管理员 PowerShell 中添加防火墙入站规则（仅允许 Linux 主服 `192.168.10.97` 访问 TCP `18766`）：
   ```powershell
   New-NetFirewallRule -DisplayName 'CompanyBid-WPS-Node-TCP-18766' -Direction Inbound -Action Allow -Protocol TCP -LocalPort 18766 -RemoteAddress 192.168.10.97
   ```
5. 在另一个窗口（或从 Linux 主服 `192.168.10.97`）探测健康状态：
   ```bash
   curl -fsS -H "X-WPS-Token: 你的TOKEN" "http://192.168.1.91:18766/health?probe=1"
   ```
   返回 `{"ok": true, "engine": "WPS", ...}` 即表示真 WPS COM 通道已就绪。
6. 配置开机自动登录并在**普通用户桌面会话**下注册开机自启计划任务：
   ```powershell
   cd C:\CompanyBidWpsNode
   powershell -NoProfile -ExecutionPolicy Bypass -File .\install-startup-task.ps1 -LinuxServerIp 192.168.10.97 -Port 18766 -SkipFirewall
   ```

> **重要提醒**：
> - 请勿将本服务包装为无桌面交互的 Windows Service（Session 0），也不要在管理员提权下运行，否则 WPS COM 会因用户级注册表/桌面会话限制无法激活。
> - `WPS_NODE_WORK_ROOT` 请使用简短、纯英文、不含隐藏点目录的路径（默认 `C:\WpsNodeWork`），避免 WPS COM 导出 PDF 触发 `E_FAIL`。
> - 专职 Windows 刷域机上尽量不要长期挂着人工打开的 WPS 窗口，避免触发 `WPS_INSTANCE_BUSY` 或残留闲置进程。
