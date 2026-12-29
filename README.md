# Green Bridge

Green Bridge 是一款基于 MCP 的跨环境任务执行工具，可在远端 Windows 主机上运行命令、跟踪任务进度并校验输出。发送端与接收端通过独立的 GitHub 私有仓库通信，无需开放入站端口。

> [!WARNING]
> **信息安全**
>
> 使用者须依据所在组织的信息分级规定和自身授权，自行确认可获取的信息级别及允许跨区传输的内容。命令和原始输出会写入 GitHub 私有仓库，系统不会自动脱敏。

[快速开始](references/setup.md) · [MCP 接口](references/green_service.md#蓝区-mcp) · [故障排查](references/setup.md#故障排查)

```mermaid
flowchart LR
    A["MCP 客户端"] <-->|"stdio"| B["蓝区 · 发送端"]
    B -->|提交任务| R[("GitHub 私有仓库")]
    R -->|获取任务| G["绿区 · Windows 接收端"]
    G -->|写入结果| R
    R -->|读取结果| B
```

## 功能

- **任务执行**　支持单条命令、异步任务和批量提交。
- **进度跟踪**　通过任务和指令 ID 跨会话查询，按需读取完整输出。
- **传输与校验**　优先使用 GitHub API，限流时回退至 Git。按提交快照校验输出长度和 SHA-256。
- **模型适配**　[Skill](SKILL.md) 针对 GPT-6.3 Astra 优化了工具选择、超时续查和结果验收的提示词。

## 快速开始

两端安装 Git 和 Python 3.10+，准备一个以 README 初始化的私有仓库。

1. [配置发送端](references/setup.md#蓝区配置)，在 MCP 客户端中添加 `green_bridge` 服务。
2. [启动 Windows 接收端](references/setup.md#绿区配置)，确认服务就绪。
3. [验证首次往返](references/setup.md#往返验证)，检查两端版本和回显结果。

任务分支的写入者可以让接收端以服务账户的权限执行命令。请仅向受信任的成员授予写入权限。

## MCP 工具

| 工具 | 用途 |
| --- | --- |
| `execute` | 执行短命令并等待结果 |
| `submit` | 提交异步任务并返回回执 |
| `submit_batch` | 批量提交独立指令 |
| `status` | 查询状态或等待任务完成 |
| `output` | 分页读取或导出标准输出和错误输出 |

## 许可证

[Apache-2.0](LICENSE) · [项目来源](references/sources.md)
