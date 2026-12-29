# 安装与验证

两端使用同一份 Green Bridge 源码或发行包。下列命令均在项目根目录运行。蓝区通过本地 MCP 服务提交任务，绿区运行 Windows 接收服务。

## 环境准备

| 项目 | 蓝区 | 绿区 |
| --- | --- | --- |
| 操作系统 | macOS、Linux 或 Windows | Windows |
| 运行环境 | Git、Python 3.10+、支持本地 stdio 服务的 MCP 客户端 | Git、Python 3.10+、PowerShell 5.1+ |
| 网络 | GitHub HTTPS 和 GitHub API | GitHub HTTPS 和 GitHub API |
| 本地数据 | `~/.green-bridge/blue/` | `%USERPROFILE%\.green-bridge\green\` |

### 仓库与权限

新建一个专用的 **GitHub 私有仓库**，勾选添加 README。源码仓库和通信仓库分别管理。下文的 `OWNER/REPO` 统一替换为通信仓库的所有者和名称，大小写与 GitHub 一致。初始化两端期间保持默认分支不变。

两端分别用运行服务的账户配置 [Git 凭据助手](https://docs.github.com/en/get-started/git-basics/caching-your-github-credentials-in-git)。使用[细粒度访问令牌](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens)时，仅选择通信仓库，授予 Contents 读写权限。凭据仅在对应设备的 Git 登录提示中输入。后台运行需要凭据助手能在无交互模式下提供凭据。

发送端写任务分支，接收端写结果分支。两侧均需读取权限。仓库维护者负责配置成员和分支权限，并确定允许执行的命令和传输的内容。标准输出、标准错误和任务参数按原文保存。

## 蓝区配置

### macOS 或 Linux

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r scripts/requirements_mcp.txt
.venv/bin/python scripts/setup_bridge.py blue --repo OWNER/REPO --create
```

### Windows PowerShell

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r scripts\requirements_mcp.txt
.\.venv\Scripts\python.exe scripts\setup_bridge.py blue --repo OWNER/REPO --create
```

`--create` 从默认分支的同一提交创建 `bridge-api/team/requests` 和 `bridge-api/team/results`。两条分支须同时创建成功，已有分支不会被覆盖。如果分支已创建且均停留在初始提交，可以省略 `--create` 接入。自定义通道时在两端初始化命令后追加相同的 `--channel 名称`。

### 在客户端添加 MCP 服务

在客户端中新增名为 `green_bridge` 的本地服务，传输方式选择 `stdio`。以下示例列出启动程序和参数，外层配置格式以客户端为准。将示例路径替换为本机绝对路径。

```json
{
  "command": "/path/to/green-bridge/.venv/bin/python",
  "args": [
    "-E", "-s", "-B",
    "/path/to/green-bridge/scripts/green_bridge_mcp.py",
    "--config", "/path/to/.green-bridge/blue/blue.json"
  ]
}
```

Windows 使用项目目录下的 `.venv\Scripts\python.exe`。配置文件路径以初始化完成时 `CHANNEL_OK` 后显示的路径为准。启动服务后，检查客户端是否列出 `execute`、`submit`、`submit_batch`、`status` 和 `output`。

### 可选的自动注册

如果使用[安装脚本](../scripts/setup_bridge.py)内置的客户端适配器，可在项目虚拟环境中运行 `python scripts/setup_bridge.py register` 自动注册服务，再用 `python scripts/setup_bridge.py check` 检查注册信息和工具列表。看到 `MCP_OK` 表示检查通过。手动接入其他客户端时跳过这一步。

## 绿区配置

用计划运行接收服务的 Windows 账户打开 PowerShell。首次初始化会检查两条分支是否位于同一基线，并在用户目录生成本机配置。

```powershell
python scripts\setup_bridge.py green --repo OWNER/REPO
```

看到 `CHANNEL_OK` 后在同一窗口启动接收端。首次验证建议使用前台模式。

```powershell
$python = python -c "import sys; print(sys.executable)"
$config = Join-Path $HOME '.green-bridge\green\green.json'
.\scripts\run_green_service.ps1 -PythonExe $python -ConfigPath $config
```

当终端或 `$HOME\.green-bridge\green\state\api-team\service.log` 出现 `API_CHANNEL_READY` 后，回到蓝区进行验证。自定义通道时将日志路径中的 `team` 换为实际名称。

### 可选的登录启动

完成首次验证并确认没有在途任务后，用 Ctrl+C 结束前台服务。在同一窗口运行以下命令，为当前账户注册普通权限的登录任务并启动服务。

```powershell
.\scripts\install_green_task.ps1 -PythonExe $python -ConfigPath $config
Get-ScheduledTask -TaskName GreenBridge | Select-Object TaskName, State
```

同名计划任务存在时安装程序会停止。再次检查服务日志中的就绪记录。登录任务在用户登录后运行，安装后请保留源码目录和 Python 路径。

## 往返验证

在客户端调用 `green_bridge` 的 `execute` 工具，发送一条固定回显指令。将 `cwd` 设为接收端已存在的目录，每次新验证使用新的 `command_id`。

```json
{
  "task_id": "bridge-check",
  "command_id": "echo-01",
  "description": "验证通信链路",
  "cwd": "C:\\Windows",
  "script": "Write-Output 'GREEN_BRIDGE_OK'"
}
```

确认 `state` 为 `completed`、`exit_code` 为 `0`、`output_complete` 与两条输出流的 `verified` 均为 `true`，且标准输出为 `GREEN_BRIDGE_OK`。将 `receiver_version` 与蓝区的 `python scripts/setup_bridge.py --version` 输出对照。若等待超时，使用原任务 ID 和指令 ID 调用 `status`，设置 `include_output=true` 继续查询。

使用自动注册方式时，也可以在项目虚拟环境中执行 `python scripts/setup_bridge.py verify`。看到 `ROUND_TRIP_OK` 和版本号表示验证通过。超时后用 `verify --resume 指令ID` 查询原指令。

## 配置与运行

默认数据目录可以通过全局参数 `--home` 指定，例如 `python scripts/setup_bridge.py --home /path/to/data blue --repo OWNER/REPO --create`。同一端的初始化、注册与验证须使用相同的数据目录。修改绿区数据目录后同步调整启动命令中的配置路径。

| 文件或目录 | 用途 |
| --- | --- |
| `blue.json` 或 `green.json` | 本机路径、Git 远端与协议版本 |
| `blue.api.json` 或 `green.api.json` | 仓库名称、通道名和基线提交 |
| `control.git/` | 独立的裸仓库，用于 Git 回退 |
| `state/api-team/` | 任务记录、查询进度、日志和结果快照 |

多个蓝区会话共用同一套配置。一个通道只运行一个绿区接收实例。迁移或升级前等待任务和回传结束，保留完整数据目录。两端均可通过 `python scripts/setup_bridge.py --version` 查询本机版本。

## 故障排查

| 现象 | 检查方法 |
| --- | --- |
| 初始化无法获取凭据 | 核对仓库名称、当前账户的凭据助手和仓库访问权限。检查默认分支是否已有提交。 |
| 提示分支已存在 | 核对仓库和通道。空通道接入时省略 `--create`，已在使用的通道应恢复原配置和状态目录。 |
| 客户端找不到工具 | 检查 `green_bridge` 是否启用，核对虚拟环境的解释器、服务脚本和 `--config` 的绝对路径，刷新工具列表。 |
| 接收端未就绪 | 先以前台方式运行，检查通道名、分支基线、凭据和 `service.log`。 |
| 提交后仍在等待 | 使用原 ID 查询 `status`。检查绿区是否在线，以及结果分支的写入权限。 |
| 版本不一致 | 核对两端 `--version` 和实际运行路径，切换至同一发行包，重启相应服务后重新验证。 |
| API 限流 | 已确认的私有通道可自动使用 Git。首次接入尚未确认仓库可见性时，等限流解除后重试。 |

更多接口和状态说明见[运行参考](green_service.md)。
