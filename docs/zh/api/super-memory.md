# 超级记忆

本功能基于 OpenViking `v0.5.7`。它为对话客户端提供回合开始时的记忆快照、回合完成后的提炼和更新，以及模型可调用的 `memories_recall`。

## Windows 本地启动与插件安装

在仓库根目录打开 PowerShell 执行以下命令。启动脚本使用当前工作区源码和 OpenViking `0.5.7` Windows 运行库，首次运行会在本地虚拟环境安装依赖。看到 `Application startup complete` 后即可使用插件，按 `Ctrl+C` 停止。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File '.\scripts\Start-SuperMemory.ps1'
```

默认服务地址为 `http://127.0.0.1:19433`，独立数据目录为 `%LOCALAPPDATA%\OpenViking\SuperMemory`。默认模式可以自动召回、手工保存，以及从以「记住：」或 `remember:` 开头的已完成回合写入明确记忆。希望从普通回合自动提炼时，给启动命令追加 `-ModelConfig 'D:\path\to\ov.conf'`，指定已有 OpenViking 模型配置。脚本读取该文件里的 `vlm` 和可选 `embedding`。

### 在 Studio 查看记忆

启动后打开 [超级记忆库](http://127.0.0.1:19433/studio/super-memory)，也可以从 Studio 左侧的「工作区」进入。列表默认按更新时间倒序展示当前用户的所有项目和全局记忆。可按项目筛选、用关键词查标题和正文，并展开查看全文。首次启动会构建 Studio，需要 Node.js 22.12+ 和 npm。修改前端源码后可用 `-BuildStudio` 重新构建。

程序也可以调用 `GET /api/v1/super-memory/memories` 查看同一列表。可传 `query`、`project`、`offset` 和 `limit`。省略 `project` 时列出当前用户的全部记录，`project=` 只查看全局记忆。

### Breezell

在已登录的 Breezell 中，从 **Box → 插件 → 已安装 → 安装本地 .vsix** 选择 `dist/super-memory/sictiy.openviking-super-memory-0.1.1.vsix`。打开本地项目后，通过命令面板执行 `OpenViking Super Memory: Check Connection`。允许聊天拦截和聊天读取后，插件可以在发消息前召回，并在回合完成后保存。允许 Agent 工具后，还可使用 `ov_memories_recall`。`Remember a Note` 命令可以直接手工保存。

主 Agent 派发任务时，插件会提示它把相关项目记忆写进子任务，临时分析子 Agent 也能通过任务说明使用这些信息。直接在子 Agent 标签页发送消息时，可以自动召回和按当前服务模式保存。由主 Agent 派发的自主回合不会自动写入记忆库。

### Codex

本地安装需要 Node.js 22 或更高版本。在仓库根目录执行下面的命令注册本地市场并安装插件。安装后在 Codex 的 **设置 → Hooks** 审阅并信任 `OpenViking Super Memory` 的 hooks，再打开新聊天。MCP 工具包括 `memories_recall`、`remember` 和 `set_resident`。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File '.\scripts\Install-SuperMemoryCodex.ps1'
```

### Antigravity

安装需要 Python、Node.js 22+ 和支持插件钩子的 Antigravity。在仓库根目录执行以下命令，会构建并安装到当前用户的 `~/.gemini/config/plugins/openviking-super-memory`。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File '.\scripts\Install-SuperMemoryAntigravity.ps1'
```

重新打开 Antigravity，在 **Customizations → Installed** 查看 **OpenViking Super Memory**，然后在本地项目中打开新会话。插件在模型调用前召回记忆，正常结束时保存「记住：…」指令。能识别当前回合的助手回复时，也会按服务器配置提交自动提炼。MCP 提供 `memories_recall`、`remember`、`set_resident` 和 `delete_memory`。插件适用于能访问同一台 OpenViking 服务的本地会话。

三个客户端打开同一个本地 Git 仓库时，用仓库根目录得到同一个项目 ID。非 Git 项目使用打开的目录。可以在一侧发送「记住：本项目预览包固定叫 preview.zip」，等该回合完成后到另一侧的新聊天询问预览包的文件名。

如需改连接，三个插件都读取 `%USERPROFILE%\.openviking\super-memory-client.json`。该文件可设置 `url`、`enabled` 和 `semantic`，配有用户密钥的服务优先通过 `OV_SUPER_MEMORY_API_KEY` 提供密钥。自动召回提交当前问题，自动提炼提交本轮用户文本和助手回复。客户端的历史会话编辑和回退暂未接入服务端记忆撤销。

## 启用

在现有 `ov.conf` 的 `server` 对象中加入 `"super_memory_enabled": true`，从此源码构建或运行 `openviking-server`。功能默认关闭。开发模式使用监听在回环地址的服务。使用 API Key 模式时，传入目标账号下的用户密钥，例如 `X-API-Key`。

记录按 OpenViking 账号、用户和项目隔离。每个客户端应为同一个项目使用稳定的 `project`，并为一条对话使用稳定的 `thread`。全局记忆属于当前用户，创建时省略 `project`。可通过 `shared_projects` 显式允许当前用户的其他项目参与自动召回，其中活跃的技能和经验还需要通过相关性门槛。超级记忆保存在 `storage.workspace/_system/super-memory/memory.db`。当前 SQLite 存储适用于单磁盘工作区，要求 OpenViking 的文件加密关闭。账号和用户删除流程会清理对应记忆。

## 对话客户端接入

1. 将用户问题发给 `POST /api/v1/super-memory/turns/begin`。请求包含 `project`、`thread`、`turn` 和 `query`，可传最近对话、当前文件、打开文件、改动路径和符号。把返回 `result.text` 作为本轮模型上下文，把 `result.id` 保存为快照 ID。相同回合修订版重复调用返回同一个快照。宿主确认这次上下文已使用后，可用相同回合标识和 `snapshot_id` 调用 `POST /api/v1/super-memory/turns/injected`，提前记录注入。回合完成时也会补记，重复提交不重复计数。
2. 让模型按需使用 MCP 的 `memories_recall`。MCP 参数使用 `search` 对象，REST 路径 `POST /api/v1/super-memory/memories/recall` 直接接收同一个对象。`query` 或 `queries` 搜索，`within` 在 `set_id` 对应的结果集内缩小，`ids` 打开 L2 原文。可按类别、优先级、活跃或休眠、更新时间过滤。`scope` 支持 `workspace`、`global` 和 `all`。
3. 对话正常完成后调用 `POST /api/v1/super-memory/turns/complete`。提交相同的 `project`、`thread`、`turn`、`revision` 与 `snapshot_id`，并附上可见 `messages`。服务用账号配置的 VLM 提炼和判重。调用方已提炼好时也可以发送结构化 `candidates`，空数组表示只确认回合注入。可附上 `code_edits`、`trajectory` 和 `verification`。客户端可以后台提交这个请求。
4. 客户端得到验证证据、用户确认、用户纠正或回滚后，可调用 `POST /api/v1/super-memory/turns/feedback`，传回合标识、原 `snapshot_id`、条目 `ids` 和事件 `kind`。要撤销整个回合，用 `POST /api/v1/super-memory/turns/reverse`，再以递增的 `revision` 提交编辑后的回合。

下面用 PowerShell 创建一条手工记忆并查看下一轮注入。`$ovHeaders` 按运行模式填写，回环开发环境可以使用空字典。

```powershell
$ovUrl = 'http://127.0.0.1:1933/api/v1/super-memory'
$ovHeaders = @{}
function Invoke-SuperMemory($Path, $Body) {
    Invoke-RestMethod -Uri "$ovUrl/$Path" -Method Post -Headers $ovHeaders `
        -ContentType 'application/json; charset=utf-8' -Body ($Body | ConvertTo-Json -Depth 8)
}
$card = Invoke-SuperMemory 'memories' @{
    project = 'demo'; l0 = '构建产物命名'; l1 = '预览包使用固定文件名'; l2 = '将预览产物保存为 preview.zip。'; priority = 'P1'
}
$turn = @{project = 'demo'; thread = 'chat-1'; turn = 'turn-1'}
$snapshot = Invoke-SuperMemory 'turns/begin' ($turn + @{query = '构建产物命名'})
$snapshot.result.text
Invoke-SuperMemory 'turns/complete' ($turn + @{snapshot_id = $snapshot.result.id; candidates = @()})
```

手工条目支持 `PUT /memories/{id}/resident`设置或取消常驻，参数为 `project` 和 `pinned`。`DELETE /memories/{id}?project=demo` 删除条目。P0 永久，P1 默认 30 天，P2 默认 7 天。到期转为休眠。每回合最多 12 条常驻与 4 条相关记忆，默认目标上限 1,250 tokens。

使用 `semantic: true` 时，服务器使用 OpenViking 账号配置的 embedding provider。向量会按模型和文本版本在本地缓存。覆盖率不足或查询向量超出等待预算时，使用文本召回。使用远程 provider 时，提炼会发送经过 OpenViking 隐私替换的回合文本，生成向量时会发送查询或 L0/L1。使用本地 provider 时，调用由本地模型处理。
