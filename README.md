# Codex Metrics 桌面端用量面板

一个零第三方依赖的本地 MCP App，用于在 Codex 桌面 App 中查看当前会话的：

- 上下文窗口使用率
- 会话累计输入、输出、缓存 token
- 缓存命中率
- 端到端近似 TPS 和上一轮 TTFT
- 轮次数、当前轮步骤数
- 会话日志提供的 5 小时/每周额度（如果上游返回）

> Codex 桌面 App 目前没有官方“输入框底部状态栏”扩展点，因此本项目采用桌面 App 原生支持的
> MCP App 方式，通过 `global` 和 `thread` 入口打开，可放在应用侧边栏、标签页或会话侧边面板中。

## 文件

- `server.py`：stdio MCP 服务，读取本机 Codex 状态数据库和 rollout 日志。
- `dashboard.html`：MCP App 面板，支持 Codex 桌面 App 的主题和 MCP Apps 宿主协议。

## 注册到 Codex

在当前机器上已使用下面的命令注册为全局 MCP 服务：

```powershell
codex mcp add codex-metrics --env PYTHONUTF8=1 -- D:\software\conda\python.exe "D:\study\codex-metrics\server.py"
```

注册后重启 Codex 桌面 App（或至少打开一个新的会话），然后：

1. 在桌面 App 的侧边栏/应用列表中打开 **Codex Metrics**。
2. 如果列表没有立即刷新，在对话中让 Codex 调用 `show_codex_metrics` 工具，工具结果会以内嵌 MCP App 形式出现，可展开到侧边栏。
3. 面板默认“自动跟随最新会话”，也可以在下拉框中选择固定会话。

## 数据来源与安全边界

- 只读访问 `~/.codex/state_5.sqlite` 和 `~/.codex/sessions/**/rollout-*.jsonl`。
- 不读取消息正文、工具输出或推理正文，只提取 token、时间、状态和步骤统计。
- 不访问网络，不修改 Codex 配置或会话文件。
- 面板只展示压缩后的会话标题，不展示完整用户提示词。

## 指标说明

- **缓存命中率**：`cached_input_tokens / input_tokens`，按会话累计值计算。
- **TPS**：使用当前轮或上一轮输出 token 除以端到端耗时，包含工具调用等待时间，因此是近似值，不是模型纯解码速度。
- **额度**：只有会话日志的 `rate_limits` 字段包含数据时显示；自定义中转站或未登录账号可能没有该字段。
- **上下文**：使用最近一次模型响应的 `total_tokens / model_context_window`。

## 卸载

```powershell
codex mcp remove codex-metrics
```

## 调试

设置环境变量 `CODEX_METRICS_DEBUG=1` 后，服务会把读取失败的诊断信息输出到标准错误，不会污染 MCP 标准输出。
