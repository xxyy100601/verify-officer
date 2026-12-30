# 验收官 verify-officer

> 给 AI 编码工作流装上真实浏览器验收门禁——只认证据，不认 AI 自述。

给“用 AI 写代码、但不手写代码”的人用的**编码验收工具**。AI 说“已修复”不算数：验收官按声明式 `verify.yaml` 驱动本机 Chrome / Edge 真点一遍、校验页面文字与路由跳转、上传文件并截图留证，输出单文件 HTML 报告与带回归告警的 `fix-prompt.md`，同时支持以 MCP Server 接入 Antigravity 等 AI 客户端完成自动探测 → 验收 → 读证据自修闭环。

- 当前版本：`v0.4.0` · 开源协议：`MIT`

![verify-officer 本地可视化控制台](docs/ui-preview.png)

## 核心特性

- **本地可视化控制台（`verify-officer ui`）**：零新增依赖、纯离线单页应用，支持最近 15 次通过率趋势条、按钮一键触发全量/冒烟/失败项/单条重跑、实时滚动日志、一键复制 `fix-prompt.md`，以及「上次通过（基线） vs 本次截图」左右并排对比。
- **普通网页 + Flutter Web 双适配**：自动识别普通 DOM 网页与 Flutter Web（CanvasKit 自动开启无障碍语义树，兼容纯 `aria-label` 首屏）。
- **真实交互与失败现场快照**：支持 `fill` / `press` / `click`（同名 `nth` + 视口外自动滚动）/ `upload` / `expect_url` / `expect_absent(for_ms)`、`macros` 步骤复用、`${ENV}` 环境变量与 `auth` 登录态复用；自动采集控制台与 4xx/5xx 网络报错，失败时截屏并附带最多 25 个当前可见可交互元素对照。
- **基线对比与回归告警**：自动匹配最近一次全量通过基线（自动跳过 `--only` / `--tag` / `--failed-only` 局部运行），新增回归项在报告顶部和 `fix-prompt.md` 置顶红标提示。
- **MCP 自验收闭环**：核心仅依赖 `playwright` + `PyYAML`；按需安装 `[mcp]` 即可通过 stdio 暴露 `verify_doctor` / `verify_inspect` / `verify_run`，让 AI 改完代码自己验收到全绿再交付。

## 快速开始

```bash
cd /path/to/verify-officer

# 0. 新项目一键初始化 verify.yaml（自动识别 Flutter / 前端 / Python / 通用 Web）
python -m verifyofficer init /path/to/your-project

# 1. 自检环境 + 配置
python -m verifyofficer doctor -c verify.yaml

# 2. 探测页面可见文本与可交互元素（帮 AI 准确写 verify.yaml）
python -m verifyofficer inspect -c verify.yaml

# 3. 跑一遍全量验收（自动与上次全量通过基线对比）
python -m verifyofficer run -c verify.yaml

# 4. 精准复测指定项、按分组标签运行，或只重跑上次失败项
python -m verifyofficer run -c verify.yaml --only home,stats
python -m verifyofficer run -c verify.yaml --tag smoke,auth
python -m verifyofficer run -c verify.yaml --failed-only

# 5. 跑完直接打开报告（支持点击截图 Lightbox 放大查看）
python -m verifyofficer run -c verify.yaml --open

# 6. 启动本地可视化控制台（趋势图 + 实时日志 + 基线截图并排对比 + 点按钮复测）
python -m verifyofficer ui -c verify.yaml
```

也可以装成命令（可选）：
- 核心 CLI：`python -m pip install -e .`（仅依赖 `playwright`、`PyYAML`）
- 启用 MCP Server：`python -m pip install -e ".[mcp]"`（按需安装 `mcp>=1.0`，未安装不影响 `init`/`run`/`inspect`/`doctor`）

浏览器启动顺序：本机 Chrome → 本机 Edge → Playwright 自带 Chromium（均不可用时给出明确安装提示）。

## 核心命令

### 1. `init` — 一键初始化新项目配置
```bash
python -m verifyofficer init [目标目录，默认当前目录] [--url http://127.0.0.1:3000/] [--force]
```
- 自动探测目标目录结构：`pubspec.yaml` / `build/web`（Flutter Web）、`package.json`（前端 Node/Vite/Next）、`pyproject.toml` / `requirements.txt`（Python Web）或通用静态项目，生成带清晰中文注释的 `verify.yaml`；
- 目标文件已存在且未传 `--force` 时拒绝覆盖并提示；
- 生成后打印 `doctor` → `inspect` → `run` 引导命令，以及一段可直接复制到 `AGENTS.md` / 反重力系统提示词中的**「AI 强制验收规则」**。

### 2. `run` — 执行验收与基线回归对比
```bash
python -m verifyofficer run -c verify.yaml [选项]
```
常用选项：
- `-c, --config <path>`：配置文件路径（默认 `./verify.yaml`）
- `--out <dir>`：覆盖产物输出目录
- `--headed`：弹出浏览器窗口看着它跑（默认无头）
- `--open`：跑完自动打开 `report.html`
- `--only <id1,id2>`：只运行指定 id 的验收点（含不存在 id 时报配置错误，退出码 2）
- `--tag <tag1,tag2>`：只运行命中任意一个指定标签（`checks[*].tags`）的验收点（无匹配时报错并退出码 2；与 `--only`、`--failed-only` 互斥）
- `--failed-only`：读取 `out_dir` 下最近一次 `report.json`，仅重跑未通过项（若上次全通过或无历史记录则友好提示并退出码 0）
- `--baseline <report.json>`：手动指定基线报告做回归对比
- `--no-baseline`：关闭自动基线对比

**自动基线与回归告警**：
- `report.json` 记录 `"partial": true/false`（使用 `--only`、`--tag` 或 `--failed-only` 时为 `true`，全量跑为 `false`）；
- 未传 `--baseline`/`--no-baseline` 时，自动在 `out_dir` 下寻找最近一次 `verdict == "passed"` 且非局部（`partial != true`）的历史 `report.json` 作为基线（兼容无 `partial` 字段的旧报告，优先选覆盖全量验收点数的记录；无历史通过记录则静默跳过）。
- 按 `check.id` 归类为 `regressed`、`fixed`、`still_failing`、`unchanged_pass`、`new`：
  - 写入 `report.json` 的 `baseline` 字段；
  - `report.html` 顶部显示醒目红色「新增回归 N 项」芯片，对应卡片显示「回归」徽章；
  - `fix-prompt.md` 自动将 `regressed` 项排在最前面，明确标注回归告警，附带截图完整绝对路径及可直接复制的失败项重跑命令。

### 3. `inspect` — 页面探测
```bash
# 复用 verify.yaml 的 serve 与 browser 配置（服务未启动则自动起并在结束后关闭）
python -m verifyofficer inspect -c examples/oral-practice/verify.yaml

# 或直接探测任意已运行页面
python -m verifyofficer inspect --url http://127.0.0.1:8088/ --width 430 --height 900

# 输出 JSON 或保存到文件
python -m verifyofficer inspect -c examples/oral-practice/verify.yaml --json --out inspect.json
```
自动识别普通网页 / Flutter Web 并开启语义树，输出页面模式、视口、可见文本片段，以及可交互元素列表（含文本、`role`/`tag`、是否可输入/可点击、`placeholder`/`aria-label`、是否在视口内、同名元素的 `nth` 序号提示）。

### 4. `ui` — 本地可视化控制台
```bash
python -m verifyofficer ui [-c verify.yaml] [--port 8765] [--no-open]
```
- 仅监听 `127.0.0.1`（端口被占用时自动顺延），全离线原生单页应用，无外部 CDN 依赖；
- 支持「有头模式」开关、一键触发**运行全量 / 只跑冒烟 (`smoke`) / 只跑失败项 / 单条重跑**（内置单任务并发锁，防止同时启动冲突）；
- 展示最近 15 次通过率趋势柱条、实时执行日志、一键复制 `fix-prompt.md`，并在存在基线截图时自动提供 **「上次通过（基线） vs 本次截图」左右并排对比**（失败/回归项默认直接展开对比）。

### 5. `doctor` — 环境与配置自检
```bash
python -m verifyofficer doctor -c examples/oral-practice/verify.yaml
```

### 6. `mcp` — 轻量 MCP Server（stdio）
```bash
python -m verifyofficer mcp
```
暴露 3 个 MCP Tool（同时兼容 `mcp 2.x` 与 `mcp 1.x`）：
- `verify_inspect(url=None, config_path=None)`：探测页面模式、可见文本与可交互元素
- `verify_run(config_path, only_ids=None, failed_only=False, tags=None, baseline=None)`：执行验收并返回结构化结论、`regressed_ids`、失败详情（含截图绝对路径与最多 25 个失败现场可交互元素快照）、报告路径与修复提示文本
- `verify_doctor(config_path=None)`：检查 Python、Playwright、浏览器与配置状态

#### Antigravity / MCP 客户端配置示例（可直接复制）

将以下配置加入 Antigravity 或其他支持 stdio MCP 的客户端 `mcp_config.json` 中（把 `cwd` 改为你的本机 `verify-officer` 仓库路径）：

```json
{
  "mcpServers": {
    "verify-officer": {
      "command": "python",
      "args": ["-m", "verifyofficer", "mcp"],
      "cwd": "/path/to/verify-officer"
    }
  }
}
```

> 首次使用 MCP Server 前，请先安装可选依赖：`python -m pip install -e ".[mcp]"`。

## verify.yaml 怎么写（含 `macros` 与 `${ENV}`）

完整例子见 `examples/oral-practice/verify.yaml`。

- **环境变量替换**：所有字符串值支持 `${VAR}` 和 `${VAR:-default}`（从 `os.environ` 读取）；如果引用了未设置且无默认值的 `${VAR}`，在配置加载阶段即报错并列出缺少的变量名，避免跑到一半才失败。
- **步骤宏 `macros`**：在顶层定义 `macros:`，然后在 `checks[*].steps`（或 `auth.steps` / 其他宏内部）写 `- use: <macro_name>` 自动展开复用；自动检测不存在的宏与循环引用。
- **登录态复用 `auth` / `use_auth`**：在顶层定义 `auth.steps`（支持 `macros` 和 `${ENV}`），给需要登录态的验收点设置 `use_auth: true`。当本次运行包含至少一条 `use_auth: true` 的验收点时，会先在独立上下文中执行一次 `auth.steps` 并保存登录态到本次 `run_dir/auth_state.json`（Cookie + `localStorage`）；随后所有 `use_auth: true` 的验收点直接复用该状态，而 `use_auth: false` 的验收点保持干净隔离。若前置登录失败，会立即中止并保留失败截图、元素快照与修复提示。
- **分组标签 `tags`**：每条验收点可设置 `tags: [smoke, auth]`，通过 `--tag smoke,auth` 或 MCP `verify_run(tags=["smoke"])` 按分组快速复测。

```yaml
project: 全栈示例应用
project_dir: .
serve:
  command: npm run dev
  host: 127.0.0.1
  port: 5173
  url: "${APP_URL:-http://127.0.0.1:5173/}"
  ready_timeout: 30
browser:
  width: 1280
  height: 800
  headed: false
  step_delay_ms: 250
  action_timeout: 6
out_dir: .verify/runs

macros:
  login:
    - action: goto
      url: /login
    - action: fill
      text: 用户名
      value: "${TEST_USER:-demo}"
    - action: fill
      text: 密码
      value: "${TEST_PASS}"
    - action: click
      text: 登录
    - action: expect_url
      contains: /dashboard

auth:
  steps:
    - use: login

checks:
  - id: upload-avatar
    title: 登录后进入工作台并上传附件
    tags: [smoke, upload]
    use_auth: true
    steps:
      - action: goto
        url: /dashboard
      - action: upload
        file: tests/fixtures/demo.png
        selector: input[type="file"]
        nth: 1
      - action: expect_text
        text: demo.png
      - action: expect_absent
        text: 上传失败
        for_ms: 1500
```

### 支持的步骤（action）

| action | 字段 | 作用 |
|---|---|---|
| `use`（宏展开） | `use: <macro_name>` | 展开顶层 `macros` 中定义的步骤列表（支持多层嵌套，自动检测循环引用） |
| `goto` | `url`（可选，默认 `serve.url`） | 打开页面；自动识别普通网页 / Flutter Web 并开启语义树（同时检查 `innerText` 与 `aria-label`） |
| `click` | `text` 必填，`role`、`nth` 可选 | 定位并点击元素；支持 `nth`（从 1 开始）区分同名元素；视口外自动滚动（普通网页 `scrollIntoView`，Flutter Web 分步滚轮） |
| `click_at` | `x`、`y` | 直接点视口坐标（比如关掉底部弹层） |
| `fill` | `text`、`value` 必填，`clear`（默认 `true`）、`nth` 可选 | 向输入框输入内容（普通网页优先定位 `<input>/<textarea>`；Flutter Web 聚焦目标语义节点后键盘输入） |
| `press` | `key` 必填 | 发送键盘按键（如 `Enter`、`Escape`、`Backspace`） |
| `upload` | `file` 必填，`selector`（默认 `input[type="file"]`）、`nth`（默认 `1`）可选 | 上传本地文件（支持相对 `project_dir` 或绝对路径，配置加载阶段即校验文件存在） |
| `expect_text` | `text`，`timeout` 可选 | 轮询等待页面文字出现；忽略多余空白、标点前空格、全半角空格差异 |
| `expect_absent` | `text`，`for_ms`（默认 `1500`）、`timeout` 可选 | 在 `for_ms` 窗口内（不超过 `timeout`）持续确认目标文字不出现，一旦出现立刻判失败 |
| `expect_url` | `contains` 或 `equals`（至少填一个），`timeout` 可选 | 轮询等待 `page.url` 包含或完全等于目标字符串，超时记录期望与实际 URL |
| `wait` | `ms` | 固定等待 |
| `screenshot` | `name` 可选 | 主动截一张图收进报告（自动清洗 Windows 非法文件名字符） |

## 诊断与产物

每次验收自动采集浏览器控制台报错与网络请求报错（HTTP `status >= 400` 及 `requestfailed`），仅作诊断记录、不单独判失败；任意步骤失败时还会自动采集**当前页面最多 25 个可见可交互元素快照**（`text`、`role`/`tag`、`in_viewport`），写入 `report.json`、`fix-prompt.md` 与 MCP `verify_run` 返回结构，方便 AI 快速区分文案变更、未跳转还是元素未渲染。

```
<项目目录>/.verify/runs/<YYYYMMDD-HHMMSS>/
  report.html          # 单文件零外链报告：结论、回归芯片、步骤、截图（支持点击放大预览）、诊断区
  report.json          # 机器可读结果（含 partial、baseline 基线对比、network_errors 与失败元素快照）
  fix-prompt.md        # 仅未通过时生成：回归项置顶告警、绝对路径失败截图、可交互元素对照与重跑命令
  auth_state.json      # 使用 auth 登录态复用时生成：供本次 use_auth: true 验收点共享
  service.log          # 被测服务本次日志（复用已有服务时没有）
  shots/               # 每条验收点的通过 / 失败 / 步骤截图
```

退出码：`0` 全部通过（或 `--failed-only` 无待重跑项） · `1` 有未通过项 · `2` 配置、依赖或运行环境出错。

## 目录结构

```
verify-officer/
  verifyofficer/
    cli.py             # 命令行：init / run / ui / inspect / doctor / mcp
    config.py          # verify.yaml 读取、${ENV} 替换、macros 展开与校验
    init_cmd.py        # 一键初始化：自动探测项目类型、生成模板与 AI 验收规则
    server.py          # 被测服务：复用 / 启动 / 整棵进程树清理
    engine.py          # 核心：Flutter 语义树适配、自动滚动、上传/URL/步骤执行与诊断
    inspect.py         # 页面探测：可见文本与可交互元素摘要
    report.py          # report.html / report.json / fix-prompt.md（含基线回归告警）
    runner.py          # 串联验收、浏览器兜底启动、基线对比与 doctor 自检
    ui_server.py       # 本地可视化控制台服务端（127.0.0.1，ThreadingHTTPServer）
    mcp_server.py      # 轻量 MCP Server（stdio）与纯 Python 工具函数
    templates/
      report.html      # 单文件验收报告模板
      ui.html          # 本地控制台单页前端（零外部依赖）
  tests/
    test_batch1.py     # v0.2 Batch 1 单元与端到端测试
    test_batch2.py     # v0.2 Batch 2 单元与端到端测试（inspect / 基线回归 / MCP）
    test_batch3.py     # v0.3 Batch 1 单元与端到端测试（env / macros / expect_url / upload / init）
    test_batch4.py     # v0.3 Batch 2 单元与端到端测试（失败元素快照 / tags / auth 复用）
    test_batch5_ui.py  # v0.4.0 本地可视化控制台 API / 安全 / 并发 / Playwright 渲染测试
  examples/oral-practice/verify.yaml
  pyproject.toml
```

## 运行测试

```bash
python -m unittest discover -s tests -v
```
