# 工人适配器

工作台通过 YAML 适配器启动工人程序、传递工单、读取回件和用量，并管理账号。适配器可调用已安装的命令行工具，也可调用工作台随附的 API 客户端。

## 现有的适配器

| 工具 | 来源 | 可信程度 | 账号方式 |
|---|---|---|---|
| Codex、Antigravity、Kimi Code、本地脚本 | 内置 | 内置支持 | 见「运行前提与依赖 → 账号与额度池」 |
| ChatGPT API (`chatgptapi`) | 直连 Responses API，制作与复核使用本地命令沙箱 | 按官方文档 | 绑定 OpenAI API Key |
| Claude Code | 内置适配器，另装 CLI | 已核对命令行参数 | 独立登录（`CLAUDE_CONFIG_DIR`，多账号并存）、Anthropic API Key |
| Gemini CLI | 内置适配器，另装 CLI | 按官方文档 | 本机 Google 登录、Gemini API Key |
| Qwen Code | 内置适配器，另装 CLI | 按官方文档 | 本机 Qwen 登录、兼容 OpenAI 的 API Key |
| OpenCode | 内置适配器，另装 CLI | 按官方文档 | 本机 `opencode auth login` 登录的服务商 |
| Cursor CLI | 内置适配器，另装 CLI | 按官方文档 | 本机 Cursor 登录、Cursor API Key |
| GitHub Copilot CLI | 内置适配器，另装 CLI | 按官方文档 | 本机 GitHub 登录、GitHub 令牌 |
| Grok CLI | 内置适配器，另装 CLI | 社区工具 | xAI API Key |

「按官方文档」和「社区工具」的适配器参数可能随工具版本变化：第一次使用请在 **账号与连接** 点 **测试连接**，结果会说明是否跑通、哪里不对。

**设置 → 调度 → 工人配置 → 工人适配器** 列出全部适配器，显示本机是否已安装、来自哪个文件；选中后可以直接 **用选中的工具新增工人**。首次使用向导的「模型工人」一步也会列出已安装的工具。

## ChatGPT API 与 Codex 分工

1. 安装 Codex CLI 或使用工作台托管版。在「工人 → ChatGPT API → 账号与连接」添加并绑定 OpenAI API Key，再点「测试连接」。连接测试会调用模型，请工人在测试目录里执行命令并读写测试文件。Windows 使用 DPAPI 保存 Key。
2. 在工人设置里把派单角色改为主力或备用。默认模型为 `gpt-6.2-sol`，可修改为账号实际可用且支持相应工具的模型。
3. 在「任务组设定 → 阶段分工」把 ChatGPT API 指派给制作或复核阶段。它可以读写该阶段授权的工作区、执行沙箱内的命令并登记交付物。外部游戏工程仍按任务组的既有边界只读引用。在任务书规划界面也可以直接选择它。

ChatGPT API 用绑定的 Key 直连 Responses API，适用项目已有的 API 额度，包括符合条件的赠送额度。Codex CLI 只提供本地命令沙箱。订阅版 Codex 使用 ChatGPT 登录。两名工人可以在同一任务组并行接单，也可以前后接力。ChatGPT API 默认只接明确指派的阶段。

## 导入与编写

- **导入适配器…**：选择别人分享的 `.yaml` 文件，或装了多个适配器的 `.zip`。每个文件导入前都会检查，有问题会逐条说明。
- **新建适配器（模板）**：在 `<数据目录>/adapters/` 生成一份带注释的模板并打开，改好后点 **重新读取**。
- 本机文件夹里的适配器与内置适配器，另装 CLI的同 id 时，以本机的为准，可以用来修正参数。
- 文件有错时不会影响其他适配器，错误显示在适配器页底部。

## 文件格式

```yaml
id: mytool                      # 小写字母开头，只用字母、数字、- 和 _；不能与内置后端同名
name: 我的 AI 命令行
status: community               # verified 已验证 / documented 按文档 / community 社区
about: 一句话说明
install: 怎么安装
homepage: https://…
default_tags: [produce, review] # 新工人默认能力
opt_in: false                   # true 时只接「任务组设定 → 阶段分工」里点名它的阶段
text_only: false                # true 时仅接文本规划和只读文字复核
detect:
  commands: [mytool]            # PATH 里的命令名；npm 安装的 .cmd 会自动找到真正入口
  paths: ['%APPDATA%\npm\node_modules\pkg\bin\mytool.exe']
  exclude: [some-shim]          # 名字相同但不是这个工具的程序
run:
  args: [-p, --output-format, json]
  prompt: stdin                 # stdin / file / arg
  model: [--model, '{model}']   # 工人设置里填了模型时追加
  models: [big, small]          # 工人设置里可选的模型
  effort: [--effort, '{effort}']
  efforts: [low, medium, high]
  read_only: [--permission-mode, plan]       # 只读复核阶段
  writable: [--permission-mode, acceptEdits] # 要改文件的阶段
  unattended: [--yolo]                        # 阶段写了 unattended_tools 时
  add_dir: [--add-dir, '{dir}']               # 额外开放运行目录和交付目录
  env: {SOME_FLAG: '1'}
output:
  format: json                  # json / stream-json / text
  verdict: [structured_output, result]   # 结论所在字段，按顺序尝试；文字里的 JSON 也能识别
  error: [is_error]             # 为 true 时视为失败
  error_text: [result]
  usage: {input_tokens: usage.input_tokens, output_tokens: usage.output_tokens, cached_tokens: usage.cache_read_input_tokens}
accounts:
  kinds: [oauth, api_key]       # oauth 需要 home_var 才能多账号并存
  required: false               # true 时工人须绑定工作台里的账号
  home_var: MYTOOL_HOME         # 每个账号一个配置文件夹
  api_key_env: MYTOOL_API_KEY
  login: [auth, login]          # 「登录 / 重新登录」运行的命令（空则打开交互界面）
  login_steps: [浏览器里登录, 完成后回工作台测试连接]
  status: [auth, status]        # 「只查登录」运行的命令
  status_ok: '"loggedIn"\s*:\s*true'
errors:
  quota: ['429', 'usage limit']   # 判为额度用完 / 限流
  auth: ['401', 'not logged in']  # 判为需要登录
```

启动参数可用的占位符：`{prompt_ref}`（一句「请阅读提示词文件并照做」的短指令）、`{prompt_file}`、`{prompt}`、`{schema_file}`、`{schema_text}`、`{result_file}`、`{run_dir}`、`{cwd}`、`{model}`、`{effort}`、`{dir}`。提示词较长，Windows 命令行有长度上限，优先用 `stdin` 或 `{prompt_ref}`。

## 工作台怎么判断结论

1. 提示词里附上回件格式（`verdict.schema.json`），并要求工具把回件 JSON 写入 `{result_file}`、最后只输出同一份 JSON。
2. 运行结束后先读这个文件；没有就按 `output` 从程序输出里找，带 ``` 代码块或前后有说明文字也能识别。
3. 退出码不为 0、或 `output.error` 字段为 true 时视为失败，按 `errors` 判断是额度、登录还是其他问题。

工人程序须能非交互运行。内置适配器，另装 CLI的 Python 客户端可用 `detect.bundled_script` 指定文件名。文本工人通过标准输出返回 JSON 回件，可用于任务书规划和只读文字复核。制作阶段需要工人具备工作区读写能力。
