# DeepSeek Harness 独立运行

本实验调用 DeepSeek 官方 `@deepseek-ai/dsh@0.2.2-rc.5` 的 `sdk-minimal`。启动脚本通过官方 SDK 的标准输入输出发送 JSON-RPC。安装单独放入实验的 `engine` 目录，Node 需满足官方包的 `>=24.9.0` 要求。

[官方版本](https://github.com/deepseek-ai/deepseek-harness/releases/tag/dsh-v0.2.2-rc.5) · [SDK 协议](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.2.2-rc.5/packages/sdk/protocol/README.md) · [MCP 配置](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.2.2-rc.5/packages/mcp/mcp-client/README.md)

下面的 PowerShell 命令在已准备官方安装、冻结材料清单和本地受控凭据后启动。每次首次运行用新的会话 ID。

```powershell
$base = (Resolve-Path .local/dsh-comparison-20261203).Path
$engine = Join-Path $base 'engine'
$python = (Resolve-Path .local/m2-venv/Scripts/python.exe).Path
$node = Join-Path $engine 'node-v24.23.0-win-x64/node.exe'
$dsh = Join-Path $engine 'dsh-app/node_modules/@deepseek-ai/dsh/lib/bin.js'
$key = (Resolve-Path .local/credentials/deepseek.key).Path
$server = (Resolve-Path experiments/deepseek_harness/server.py).Path
$prompt = (Resolve-Path experiments/deepseek_harness/business-semi-finished.zh.md).Path
$manifest = Join-Path $base 'knowledge/manifest.private.local.json'
$output = Join-Path $base 'jiuquan/semi-finished'

& $python -B experiments/deepseek_harness/runner/run_sdk.py `
  --engine $engine --node $node --cli $dsh --key-file $key `
  --mcp-command $python --mcp-arg=-B --mcp-arg=$server `
  --mcp-arg=--manifest --mcp-arg=$manifest --mcp-arg=--output --mcp-arg=$output `
  --mcp-arg=--mode --mcp-arg=semi-finished `
  --mcp-namespace bid --enable-mcp-ocr `
  --session-id jiuquan-semi-v1 --effort low --prompt $prompt
```

每个会话单独使用空工作区、运行配置和本地持久化目录。Shell、文件工具、会话日志上传及扩展上报均关闭。模型请求只允许官网 Messages 接口和当前 MCP 命名空间中的工具。图像通过官方适配器的内联方式发给模型。启用 `--enable-mcp-ocr` 时，本地 MCP 获得独立官网 OCR 的凭据文件路径。

`sdk-trace.jsonl` 保存 SDK 消息回执、步骤、工具调用及模型可用用量。`provider-calls.jsonl` 保存每次 Messages 请求的耗时、服务端消息 ID、账本用量及图像计数。原始会话和答复保存在同一个受控会话目录。模型 SDK 产物与 OCR 工具的原始账本各自留存。

恢复时使用相同设置与会话 ID，把 `--prompt $prompt` 换为 `--resume`。这只恢复会话。在同一命令增加新的 `--prompt` 可发跟进指令。重复提示会根据已经记录的 SHA-256 拒绝发送。若模型回合中断，先检查 MCP 已保存分段与发布回执，然后用新的跟进提示继续。
