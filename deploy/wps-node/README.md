# Windows 独立 WPS 刷域轻节点部署说明

本服务专门部署在内网常开 Windows 服务器上，为 Linux 主服提供真 WPS Writer COM 自动更新目录/页码与实页 PDF 导出能力。

## 特点
- **零外部依赖**：仅需 Python 3.10+ 与已激活的 WPS Writer，无需联网 `pip install`，无需 PostgreSQL / Node / Docker。
- **单队列串行锁**：多人同时生成标书或做终稿体检时自动排队串行刷域，避免 `WPS_INSTANCE_BUSY`。
- **局域网 Token 鉴权**：通过 `X-WPS-Token` 与 Linux 侧共享令牌校验，并建议在 Windows 防火墙仅放行 Linux 主服 IP（如 `192.168.10.97`）。

## 5 分钟部署步骤

1. 将本目录（离线发布包中的 `wps-node/`，含 `wps_refresh_server.py`、`wps_export.ps1`、`start-wps-node.ps1`、`install-startup-task.ps1`）拷到 Windows 服务器固定路径，例如 `C:\CompanyBidWpsNode`。
2. 复制 `.env.example` 为 `.env`，修改 `WPS_NODE_TOKEN`（与 Linux 主服 `.env` 的 `COMPANY_BID_WPS_REMOTE_TOKEN` 完全一致）。
3. **用安装了 WPS 的普通账号打开普通权限 PowerShell（不要“以管理员身份运行”）**，先手动启动测试：
   ```powershell
   cd C:\CompanyBidWpsNode
   .\start-wps-node.ps1
   ```
4. 在另一个窗口（或从 Linux 主服 `192.168.10.97`）探测健康状态：
   ```bash
   curl -H "X-WPS-Token: 你的TOKEN" "http://<Windows服务器IP>:18766/health?probe=1"
   ```
   返回 `{"ok": true, "engine": "WPS", ...}` 即表示真 WPS COM 通道已就绪。
5. 配置开机自动登录并在普通用户桌面会话下运行 `.\install-startup-task.ps1` 注册自启任务（防火墙规则需在管理员 PowerShell 中单独执行提示的那条命令）。

> **重要提醒**：
> - 请勿将本服务包装为无桌面交互的 Windows Service（Session 0），也不要在管理员提权下运行，否则 WPS COM 会因用户级注册表/桌面会话限制无法激活。
> - `WPS_NODE_WORK_ROOT` 请使用简短、纯英文、不含隐藏点目录的路径（例如 `C:\WpsNodeWork`），避免 WPS COM 导出 PDF 触发 `E_FAIL`。
> - 专职 Windows 刷域机上尽量不要长期挂着人工打开的 WPS 窗口，避免触发 `WPS_INSTANCE_BUSY` 或残留闲置进程。
