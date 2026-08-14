# ChatGPT Web Local Codex Bridge

将已登录的 ChatGPT 网页作为模型后端，并通过本地 OpenAI-compatible Bridge 接入 CCSwitch 与 Codex。网页模型决定下一步动作；Codex 仍在本机执行 shell、文件读写、测试、sandbox 与审批。

> 本项目是本地实验桥接层，不是官方 API，也不适合暴露到公网或作为生产级服务。

## 架构与地址

路由模式中有两条不同的本地地址，请不要混用。

| 地址 | 角色 | 谁连接它 |
|---|---|---|
| http://127.0.0.1:8000/v1 | 本项目的 Bridge OpenAI-compatible API | CCSwitch 的上游 Provider |
| http://127.0.0.1:15721/v1 | CCSwitch 路由模式的 OpenAI-compatible 入口 | Codex |

15721 是你当前的 CCSwitch 路由监听端口。若 CCSwitch 页面显示的路由 Base URL 不带 /v1，以页面显示值为准；下文使用常见的 OpenAI-compatible /v1 路径。

    Codex
      |
      | requests: http://127.0.0.1:15721/v1
      v
    CCSwitch Router
      |
      | selected upstream: http://127.0.0.1:8000/v1
      v
    ChatGPT Web Local Bridge (server.py)
      |
      | /poll_task and /push_chunk
      v
    Tampermonkey script in ChatGPT Web
      |
      v
    ChatGPT Web

## 项目组成

| 文件或组件 | 作用 |
|---|---|
| server.py | FastAPI 服务、OpenAI-compatible 协议转换、浏览器任务调度、工具调用 JSON 容错解析 |
| tampermonkey-script.js | 在 ChatGPT 页面轮询本地任务、输入 Prompt、抓取回答并回传 Bridge |
| requirements.txt | Python 运行与测试依赖 |
| tests/test_protocol.py | 服务端协议、工具调用 JSON 解析回归测试 |
| tests/test_tampermonkey_watcher.js | 浏览器回答稳定检测回归测试 |
| .bridge_uploads/ | 服务启动时创建的本地上传缓存目录 |
| CCSwitch Router | 选择上游 Provider，并向 Codex 暴露统一路由入口 |
| Codex | 唯一真正执行本地工具、权限审批和 sandbox 的 Agent 宿主 |

工具调用闭环：

    1. Codex 把用户请求和可用工具发送到 CCSwitch Router。
    2. Router 将请求转发给本项目 Bridge。
    3. Bridge 将请求组织为网页 Prompt；油猴脚本把它交给 ChatGPT Web。
    4. 网页模型返回 final 或 tool_call JSON。
    5. Bridge 把它转换为 OpenAI-compatible 响应。
    6. Codex 在本机执行被请求的工具，并将真实结果发起下一轮请求。
    7. 重复直到模型返回 final。

Bridge 不会执行命令，也不会伪造命令输出或文件修改结果。

## 部署前准备

- Python 3.10 或更高版本。
- 已安装并启用 Tampermonkey 的浏览器。
- 可正常登录和使用的 https://chatgpt.com/ 页面。
- 已启用路由模式的 CCSwitch；本机路由地址为 127.0.0.1:15721。
- Codex 可通过 CCSwitch Router 发起 OpenAI-compatible 请求。

文档中的两个关键地址：

    Bridge API Base       = http://127.0.0.1:8000/v1
    CCSwitch Router Base  = http://127.0.0.1:15721/v1

# 第一步：安装油猴脚本

油猴脚本是 Bridge 与 ChatGPT 网页之间的浏览器端通信层。它直接访问本机 8000，不经过 CCSwitch 的 15721 路由端口。

## 1. 安装并启用 Tampermonkey

在 Chrome、Edge 或 Firefox 中安装 Tampermonkey 扩展，然后确认扩展处于启用状态。

## 2. 创建脚本

1. 打开 Tampermonkey Dashboard。
2. 创建新脚本并删除默认模板。
3. 将仓库中的 tampermonkey-script.js 完整复制进去并保存。
4. 打开或刷新 https://chatgpt.com/。

脚本顶部的默认本地地址是：

    const BRIDGE_BASE = 'http://127.0.0.1:8000';

若设置了 BRIDGE_PORT=9000，需要同步修改为：

    const BRIDGE_BASE = 'http://127.0.0.1:9000';

若 Bridge 不在 127.0.0.1，还要把脚本元数据中的 @connect 127.0.0.1 改为对应主机。建议始终保持同一台机器上的回环地址。

## 3. 确认浏览器端已连接

打开浏览器开发者工具 Console。页面加载后应出现类似日志：

    [Bridge] Tampermonkey bridge 28.1-quality-parity loaded

使用时保持一个已登录、启用脚本的 ChatGPT 页面打开。多个标签页同时轮询会争抢任务，不建议这样使用。

## 4. 可选：开启浏览器端认证

默认代码允许本地未认证访问。若你将 BRIDGE_ALLOW_INSECURE=0，请在服务端设置 BRIDGE_API_KEY，并在油猴脚本中填入同一个值：

    const BRIDGE_TOKEN = 'replace-with-the-browser-token';

服务端使用 BRIDGE_BROWSER_TOKEN 时优先校验该值；未设置时回退到 BRIDGE_API_KEY。

# 第二步：部署本地 Bridge 服务

## 1. 创建虚拟环境并安装依赖

    cd /home/zyz/All/bridge
    python3 -m venv venv
    ./venv/bin/python -m pip install --upgrade pip
    ./venv/bin/python -m pip install -r requirements.txt

Windows PowerShell 可使用等价的 venv\Scripts\python.exe 路径。

## 2. 启动服务

最小启动方式：

    cd /home/zyz/All/bridge
    ./venv/bin/python server.py

默认监听 127.0.0.1:8000，启动后会创建 .bridge_uploads/，并显示：

    Uvicorn running on http://127.0.0.1:8000

推荐显式传入实际工作区。该路径只作为网页模型上下文提示，不能绕过 Codex 的文件权限或 sandbox：

    cd /home/zyz/All/bridge
    BRIDGE_WORKSPACE=/path/to/your/project ./venv/bin/python server.py

常用的完整本地启动示例：

    cd /home/zyz/All/bridge
    BRIDGE_HOST=127.0.0.1 \
    BRIDGE_PORT=8000 \
    BRIDGE_MODEL=gpt-4o \
    BRIDGE_WORKSPACE=/path/to/your/project \
    ./venv/bin/python server.py

## 3. 检查服务

在另一个终端执行：

    curl http://127.0.0.1:8000/healthz
    curl http://127.0.0.1:8000/v1/models

/healthz 应返回包含 status: ok 的 JSON；/v1/models 会列出 Bridge 暴露给 CCSwitch 的模型名称。

## 4. Bridge API 与环境变量

| 接口 | 用途 |
|---|---|
| GET /healthz | 本地健康检查 |
| GET /v1/models | OpenAI-compatible 模型列表 |
| POST /v1/responses | 推荐的 Responses API |
| POST /v1/chat/completions | Chat Completions 兼容接口 |
| POST /upload | 上传文件到 Bridge 缓存目录 |
| GET /files/{filename} | 读取上传缓存文件 |
| GET /poll_task | 油猴脚本获取待处理任务 |
| POST /push_chunk | 油猴脚本回传网页回答 |

| 环境变量 | 默认值 | 说明 |
|---|---:|---|
| BRIDGE_HOST | 127.0.0.1 | HTTP 监听地址 |
| BRIDGE_PORT | 8000 | HTTP 监听端口 |
| BRIDGE_MODEL | gpt-4o | 默认模型名 |
| BRIDGE_MODELS | BRIDGE_MODEL | /v1/models 返回的逗号分隔模型名 |
| BRIDGE_WORKSPACE | 当前启动目录 | 传给网页模型的工作区提示 |
| BRIDGE_POLL_TIMEOUT | 8 | 浏览器端长轮询等待秒数 |
| BRIDGE_TASK_TIMEOUT | 240 | 单轮网页任务超时秒数 |
| BRIDGE_PARSE_RETRIES | 2 | 工具调用 JSON 校正重试次数 |
| BRIDGE_FRESH_CHAT | 0 | 1 为每个初始任务新开网页会话；0 复用当前会话 |
| BRIDGE_DEBUG | 关闭 | 1、true、yes 或 on 时输出额外调试日志 |
| BRIDGE_API_KEY | 空 | API 请求认证令牌 |
| BRIDGE_BROWSER_TOKEN | 回退到 BRIDGE_API_KEY | 油猴端认证令牌 |
| BRIDGE_ALLOW_INSECURE | 1 | 0 时要求 API 与浏览器端认证 |
| BRIDGE_UPLOAD_DIR | .bridge_uploads/ | 上传缓存目录 |

当前代码默认 BRIDGE_FRESH_CHAT=0。若希望每个新任务都打开新的 ChatGPT 会话，显式设置：

    BRIDGE_FRESH_CHAT=1 ./venv/bin/python server.py

开启调试日志：

    BRIDGE_DEBUG=1 ./venv/bin/python server.py

## 5. 本机认证建议

仅在单机回环访问时，默认未认证模式可用于调试。若希望为 8000 接口加令牌保护：

    BRIDGE_ALLOW_INSECURE=0 \
    BRIDGE_API_KEY=replace-with-a-long-random-value \
    BRIDGE_BROWSER_TOKEN=replace-with-a-long-random-value \
    ./venv/bin/python server.py

此时需要同时完成三项配置：

- 在油猴脚本 BRIDGE_TOKEN 中填入浏览器令牌。
- 在 CCSwitch 上游 Provider 的 API Key 中填入 BRIDGE_API_KEY。
- 若 Codex 只连接 CCSwitch Router，则 Codex 使用的是 Router 自身要求的凭据，而不是 Bridge 凭据。

# 第三步：配置 CCSwitch 路由模式与 Codex

路由模式分为两个配置面：先把 Bridge 添加为 CCSwitch 的上游 Provider，再让 Codex 只连接 CCSwitch 的本地路由入口。

## 1. 在 CCSwitch 添加 Bridge 上游 Provider

在 CCSwitch 的 Provider 或 Upstream 页面新增 OpenAI 或 OpenAI-compatible Provider。不同 CCSwitch 版本的字段名称可能略有不同，按语义填写即可：

| Provider 字段 | 推荐值 |
|---|---|
| 名称 | ChatGPT Web Bridge |
| 类型 | OpenAI 或 OpenAI-compatible |
| 上游 Base URL | http://127.0.0.1:8000/v1 |
| API Key | 未认证时可填任意非空值；认证时填写 BRIDGE_API_KEY |
| 模型 | gpt-4o，或 /v1/models 中实际返回的模型名 |
| API Format | OpenAI Responses；只有上游不支持时才选 Chat Completions |

这里必须填 Bridge 的 8000 地址。不要填 15721，因为 15721 是 CCSwitch 自己的路由入口。

确认模型名：

    curl http://127.0.0.1:8000/v1/models

## 2. 启用路由并绑定模型

在 CCSwitch 的路由设置中：

1. 在 Settings > Advanced > Routing Service 中启用路由主开关。
2. 在 App Routing 区域启用 Codex Routing。
3. 确认监听地址为 127.0.0.1:15721。
4. 在 Provider 列表启用 ChatGPT Web Bridge，并确认模型名或模型映射能匹配 Codex 请求。
5. 保存并应用配置。

路由模式要求模型名能匹配规则。若 Codex 请求 gpt-5.6，而 Bridge 只暴露 gpt-4o，应在 CCSwitch 中建立模型别名或映射，或把 Bridge 的 BRIDGE_MODEL 与 BRIDGE_MODELS 配置为路由规则使用的名称。

例如让 Bridge 同时声明两个可路由模型名：

    BRIDGE_MODEL=gpt-4o \
    BRIDGE_MODELS=gpt-4o,gpt-5.6 \
    ./venv/bin/python server.py

模型名只是路由与协议标识，ChatGPT 网页端不会因为它而自动切换网页所选模型。

## 3. 将 Codex 指向 CCSwitch Router

开启 Codex Routing 后，CCSwitch 会接管 Codex 的运行时配置并将 Base URL 指向 Router：

    http://127.0.0.1:15721/v1

对应的运行时配置概念如下。通常由 CCSwitch 自动写入，不建议在路由模式下手工维护同一组字段：

    base_url = "http://127.0.0.1:15721/v1"
    model = "gpt-4o"
    wire_api = "responses"
    api_key = "<CCSwitch 管理的占位值>"

要点：

- 路由模式下，Codex 不直接连接 http://127.0.0.1:8000/v1；Bridge 地址只填写在 CCSwitch 上游 Provider 中。
- CCSwitch 会将本地路由地址和占位认证写入 Codex 运行时配置；真实 Bridge API Key 保留在 CCSwitch Provider 中。
- responses 能较完整传递 Agent 工具定义，应保持启用。若上游明确仅支持 Chat Completions，再由路由功能负责协议转换。
- 若 CCSwitch 明确显示 Router Base URL 为 http://127.0.0.1:15721，不要额外猜测路径；直接使用界面给出的值。

路由启用、关闭或切换 Provider 后，请新开一个 Codex 终端会话，确保它读取到 CCSwitch 最新写入的配置。日常在路由已运行时切换上游 Provider，一般由 CCSwitch 热切换完成。

参考 CCSwitch 官方路由说明：https://cc-switch.cc/tutorials/app-routing

## 4. 路由模式验收顺序

    1. Bridge 健康：curl http://127.0.0.1:8000/healthz
    2. Bridge 模型：curl http://127.0.0.1:8000/v1/models
    3. CCSwitch Router：确认 127.0.0.1:15721 已监听且路由已启用
    4. 路由规则：模型名 -> ChatGPT Web Bridge 上游
    5. Codex Base URL：指向 127.0.0.1:15721 的 Router Base URL
    6. ChatGPT 页面：油猴脚本已加载并保持打开

启动 Codex 前进入实际项目目录：

    cd /path/to/your/project
    codex

## 部署验证

先验证代码与本地服务：

    cd /home/zyz/All/bridge
    PYTHONDONTWRITEBYTECODE=1 ./venv/bin/python -m py_compile server.py
    PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 ./venv/bin/python -m pytest tests -q
    curl http://127.0.0.1:8000/healthz
    curl http://127.0.0.1:8000/v1/models

然后从 Codex 发送两类请求：

    请只回复：bridge route test

    读取当前项目的 README.md 第一行，然后告诉我内容。

第二个请求能验证工具闭环。Bridge 终端应先记录请求与工具列表，随后出现浏览器回传和已解析的工具调用；Codex 则应在本地执行读取操作并返回真实结果。

## 常见问题

### Codex 连不上 127.0.0.1:15721

这表示问题位于 CCSwitch Router 层，而不是 Bridge。检查 Router 是否启用、端口是否确为 15721、是否被其他进程占用，以及 Codex 使用的 Base URL 是否与 CCSwitch 页面显示值一致。

### Router 可以连接，但 Bridge 没有收到请求

检查 CCSwitch 路由规则的模型名与 Codex 实际请求模型是否匹配，并确认被选中的上游 Provider 是 http://127.0.0.1:8000/v1。

### Bridge 收到请求，但日志显示 tools=NONE

当前请求没有传递工具定义。检查 Codex 集成是否使用支持工具调用的模式，优先切换到 Responses API；Bridge 不会自行注入本地工具白名单。

### /healthz 正常，但网页端不处理任务

检查 ChatGPT 标签页是否登录、油猴脚本是否启用、Console 是否有 Bridge 加载日志，以及脚本内 BRIDGE_BASE 是否仍指向实际 Bridge 地址。只保留一个启用该脚本的 ChatGPT 标签页。

### 网页已经显示工具调用，Codex 仍在等待

确认油猴脚本已更新到仓库最新版本并刷新 ChatGPT 页面。查看 Bridge 日志是否出现：

    browser text
    parsed tool calls

若只出现 /push_chunk 而没有上述日志，浏览器端没有完成回传；重新保存油猴脚本并刷新页面后再试。

### 返回 401 或认证失败

认证开启后有三组独立关系：油猴到 Bridge、CCSwitch 上游到 Bridge、Codex 到 CCSwitch Router。分别检查对应令牌，而不要把 Router 令牌误填为 Bridge 令牌。

### 修改 Bridge 端口后不工作

例如修改为 BRIDGE_PORT=9000 后，需要同时更新：

- 油猴脚本的 BRIDGE_BASE。
- CCSwitch 上游 Provider 的 Base URL，例如 http://127.0.0.1:9000/v1。
- 不需要改变 Codex 的 15721 Router Base URL，除非 CCSwitch Router 自身端口也变化。

## 安全与限制

- 默认监听 127.0.0.1。不要将 Bridge 或 Router 直接暴露到公网。
- 请求可能携带用户 Prompt、工具描述、工作区提示和工具执行结果；只在可信本机环境中使用。
- Bridge 依赖 ChatGPT 网页 DOM、登录状态和网页可用性。网页结构变化或会话异常可能导致任务失败。
- 网页模式无法与官方 API 的模型、速率、隐藏上下文或稳定性完全等价。
- Codex 的 sandbox、审批和本地权限仍然有效，Bridge 不会绕过它们。

## 日常启动速查

    1. 打开一个已登录的 ChatGPT 页面，确认油猴脚本加载。
    2. 启动 Bridge，确认 http://127.0.0.1:8000/healthz 返回 ok。
    3. 在 CCSwitch 启用 Router，并确认模型路由到 ChatGPT Web Bridge Provider。
    4. 启动 Codex；其 Base URL 指向 http://127.0.0.1:15721/v1。

    Codex -> CCSwitch Router:15721 -> Bridge:8000 -> Tampermonkey -> ChatGPT Web
