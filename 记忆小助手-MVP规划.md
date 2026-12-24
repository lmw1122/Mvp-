# 「记忆小助手」MVP 开发规划（AI 直接执行版）

> 版本 v1.0 · 2026-12-23
> 用途：交给 AI 编码代理（Claude Code / Codex 等）直接实现。
> **本文件是唯一需求源。P0 必须全部实现；P1 时间富余再做。半天（约 4 小时）内交付。**

---

## 0. 一句话目标

做一个本机运行、单页可演示的「个人记忆助手」最小闭环：
**自然语言 → 任务 IR → 歧义澄清 → 预览确认 → 执行（待办 / 邮件草稿）→ 记忆写入 / 纠正 / 失效 → Trace 可查**。

背景：三夏云「智能体开发工程师」岗位（联想研究院 个人记忆助手 / 工程记忆助手）。Demo 要能回答 JD 里最难的问题：记忆怎么受控、任务怎么可靠执行、出错怎么追溯。

---

## 1. 交付边界

### P0（必须全部实现）
- 3 个演示场景：①建待办+同名澄清；②邮件草稿+失败重试；③偏好纠正+来源失效+账号隔离
- 记忆的写入 / 召回 / 纠正 / 失效（来源、账号、权限范围、生效/过期、状态、失效原因）
- 任务 IR、澄清、预览、确认、取消、幂等
- Trace 时间线持久化（trace_id、步骤、耗时、模型/prompt 版本、工具回执）
- **无 LLM API Key 也能完整演示**（规则兜底）
- 种子数据 + 重置接口；README + 3 分钟演示稿

### 明确不做（Non-goals）
- 不真发邮件、不接真实日历/通讯录、不接真实记忆 SDK（只做 `MemorySDK` 适配层）
- 不做向量检索/Embedding（SQLite LIKE/FTS5 即可）、不做真实 MCP Server、不做多 Agent
- 不做 KV Cache 实验、不做完整评测平台、不做真实 Windows 桌面打包（P1 可加 pywebview 壳）
- 不引入前端构建链（不用 React/Vite/Node），一个 `index.html` + 原生 JS/CSS 即可

---

## 2. 技术栈 / 目录 / 启动

- Python 3.11+，FastAPI，Uvicorn，SQLite（标准库 sqlite3）
- 前端：单页原生 HTML/CSS/JS（Fetch API）
- LLM（可选）：OpenAI 兼容接口；环境变量 `LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL`
- 可选桌面壳：pywebview（P1）
- 时区统一 `Asia/Shanghai`；时间存 ISO 8601 字符串

```
E:\ClassPlayback\offer\memory-assistant\
  app/
    main.py        # FastAPI 路由
    db.py          # 建表 / 种子数据 / 重置
    memory_sdk.py  # Mock MemorySDK 适配层
    intent.py      # 意图+IR 抽取（LLM + 规则兜底）
    actions.py     # 澄清/预览/确认/待办/邮件
    trace.py       # Trace 记录
  static/
    index.html
  requirements.txt
  README.md
  DEMO.md          # 3 分钟演示脚本
```

启动命令（写进 README）：

```bash
pip install -r requirements.txt
uvicorn app.main:app --port 8000
# 打开 http://127.0.0.1:8000
```

`requirements.txt` 只允许：`fastapi`、`uvicorn`、`pydantic`、`httpx`（发 LLM 请求用；可不用）。

---

## 3. 数据模型（SQLite，直接按此建表）

```sql
CREATE TABLE accounts (
  id TEXT PRIMARY KEY, name TEXT NOT NULL
);
CREATE TABLE contacts (
  id TEXT PRIMARY KEY, account_id TEXT NOT NULL,
  name TEXT NOT NULL, department TEXT, email TEXT
);
CREATE TABLE memories (
  id TEXT PRIMARY KEY,
  account_id TEXT NOT NULL,
  content TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'fact',        -- preference | fact | event
  topic TEXT,                                -- 同 topic 的偏好用于纠正
  source_type TEXT NOT NULL,                 -- chat | file | screenshot | seed
  source_ref TEXT NOT NULL,                  -- 来源唯一标识
  permission_scope TEXT NOT NULL DEFAULT 'user:default',
  effective_at TEXT NOT NULL,                -- ISO8601
  expires_at TEXT,                           -- 可空；过期后不可召回
  status TEXT NOT NULL DEFAULT 'active',     -- active | invalid
  invalid_reason TEXT,                       -- superseded_by | source_deleted | revoked
  superseded_by TEXT,
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE tasks (
  id TEXT PRIMARY KEY, account_id TEXT NOT NULL,
  title TEXT NOT NULL, due_at TEXT, participants TEXT, location TEXT,
  status TEXT NOT NULL DEFAULT 'todo', created_at TEXT NOT NULL, source_ref TEXT
);
CREATE TABLE email_drafts (
  id TEXT PRIMARY KEY, account_id TEXT NOT NULL,
  to_contact_id TEXT, to_email TEXT, subject TEXT, body TEXT,
  status TEXT NOT NULL DEFAULT 'draft',      -- draft | sent | cancelled | failed
  source_refs TEXT, created_at TEXT NOT NULL
);
CREATE TABLE messages (
  id TEXT PRIMARY KEY, account_id TEXT NOT NULL, session_id TEXT NOT NULL,
  role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE pending_actions (
  id TEXT PRIMARY KEY, account_id TEXT NOT NULL, session_id TEXT NOT NULL,
  trace_id TEXT NOT NULL, type TEXT NOT NULL,   -- create_todo | draft_email
  ir_json TEXT NOT NULL, status TEXT NOT NULL,  -- needs_clarification | needs_confirmation | executed | cancelled
  selected_option TEXT, created_at TEXT NOT NULL
);
CREATE TABLE trace_spans (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  trace_id TEXT NOT NULL, account_id TEXT, session_id TEXT,
  step TEXT NOT NULL,        -- intent | ir | contact_search | memory_search | clarify | preview | confirm | tool_call | tool_retry | execute | memory_write | memory_invalidate
  name TEXT, status TEXT NOT NULL, latency_ms INTEGER,
  model TEXT, prompt_version TEXT,
  input_summary TEXT, output_summary TEXT, error TEXT,
  created_at TEXT NOT NULL
);
```

### 种子数据（写死在 db.py，`reset` 时恢复）

- accounts：`A / 默认账号`，`B / 工作账号`
- contacts：
  - A：`c_z1` 张伟 / 产品部 / zhangwei@prod.example；`c_z2` 张伟 / 采购部 / zhangwei@procurement.example；`c_l1` 李娜 / 人事部 / lina@hr.example
  - B：`c_b1` 张伟 / 销售部 / zhangwei@sales.example；`c_b2` 王强 / 行政部
- memories（全部 `active`，除特别说明）：
  - `m_seed_like_spicy`：content=`用户喜欢吃辣`，kind=`preference`，topic=`饮食偏好`，source_type=`seed`，source_ref=`seed-src-002`，permission_scope=`user:default`
  - `m_seed_review_1`：content=`上周三和李娜开了复盘会`，kind=`event`，source_type=`file`，source_ref=`seed-src-001`
  - `m_seed_review_2`：content=`复盘会结论：周五前提交报告`，kind=`fact`，source_type=`file`，source_ref=`seed-src-001`
  - `m_seed_expired`：content=`用户去年住在大兴`，kind=`fact`，source_ref=`seed-src-003`，`expires_at` 设为过去时间（用于证明过期不召回）
  - B：`m_seed_b_travel`：content=`B 账号专用：出差偏好高铁`，kind=`preference`，topic=`出行偏好`，source_ref=`seed-src-b1`
- tasks / email_drafts / messages / pending_actions / trace_spans 初始为空

---

## 4. 三个演示场景

### 场景 1：创建待办（同名澄清 + 预览确认 + 记忆写入）
- 输入：`明天下午三点和张伟开项目会，在上地联想大厦`
- 期望：IR：intent=`create_todo`，title 含「项目会」，time.raw=`明天下午三点`、time.resolved=明天 15:00（ISO），participants 含张伟，location=`上地联想大厦`，auth_scope=`calendar:write`。
- 因为 A 账号有 **两个张伟**：必须先返回澄清（选项：产品部张伟 / 采购部张伟）；澄清阶段**不创建待办、不写记忆**。
- 选择 `c_z1` 后生成预览（标题/时间/参与人/地点），**待确认**。
- 确认后：写入 tasks；写入一条 memory（source_type=`chat`，source_ref=该用户消息 id，content 含张伟/项目会/时间）；Trace 含 intent→contact_search→clarify→preview→confirm→execute→memory_write。
- 取消/拒绝：不写 tasks/memories，pending 状态 `cancelled`。

### 场景 2：邮件草稿（预览确认 + 失败重试）
- 前置：同 session 已执行场景 1（已选中的张伟=`c_z1`）。
- 输入：`给张伟发邮件，说明天会议改到 4 点`
- 期望：intent=`draft_email`；to=`c_z1`；正文含「明天」「会议改到 16:00」「上地联想大厦」，并引用场景 1 的 task/memory 来源；**先预览**，不自动发送；确认后才 mock 发送。
- 「模拟发送失败一次」开关打开时：第一次工具调用失败并写 trace（tool_call error），自动重试一次成功（tool_retry），最终 email_drafts.status=`sent`；关闭时一次成功。
- 取消则不发送、不产生成功发送记录。

### 场景 3：偏好纠正 + 来源失效 + 账号隔离
- 输入：`以后我不吃辣` → 新增 active memory（kind=`preference`，topic=`饮食偏好`，content=`用户不吃辣`）；`m_seed_like_spicy` 变 `invalid`，`invalid_reason=superseded_by`，`superseded_by`=新 id；仍保留历史行。召回查询「辣」只返回新记忆。
- 记忆面板对 source_ref=`seed-src-001` 提供「撤销来源」按钮：点击后该来源下所有 active memory 变 `invalid`，`invalid_reason=source_deleted`；历史行保留、列表可见；召回「复盘」不再返回。
- 账号下拉切换到 B：列表/召回只能看到 B 的种子记忆；切回 A 恢复。
- 召回测试统一规则：只返回**当前账号 + active + effective_at≤now + (expires_at 为空或 >now)** 的记忆。

---

## 5. 接口约定（最小集；字段可加不可改语义）

| 方法 | 路径 | 请求 | 响应要点 |
|---|---|---|---|
| GET | `/` | - | `static/index.html` |
| GET | `/api/health` | - | `{ok:true}` |
| GET | `/api/state?account_id=A&session_id=demo` | - | accounts、contacts、memories（含 invalid）、tasks、email_drafts、最近 20 条 traces |
| POST | `/api/chat` | `{session_id, account_id, message}` | `trace_id`、`status`（needs_clarification/needs_confirmation/done/error）、`reply`、`ir`、`pending_id`、`options`、`preview` |
| POST | `/api/pending/{id}/option` | `{contact_id}` | 选完澄清选项后返回 `status=needs_confirmation` + `preview`（同一 `trace_id`） |
| POST | `/api/pending/{id}/confirm` | `{decision:"confirm"\|"cancel", simulate_failure:false}` | 执行/取消结果；同一 pending 重复确认必须幂等（不产生第二份 task/email） |
| POST | `/api/memories/recall` | `{account_id, query}` | 仅返回 active + 账号匹配 + 时效有效 的记忆数组 |
| POST | `/api/sources/invalidate` | `{account_id, source_ref, reason:"source_deleted"}` | `{invalidated:n}`；只改该 source 下 active 记忆 |
| POST | `/api/demo/reset` | - | 重置为种子数据（清空 task/email/pending/trace/messages） |
| GET | `/api/traces?account_id=A` | - | 按 trace 聚合的 spans 列表（最近的在前） |

`/api/chat` 示例返回：

```json
{
  "trace_id": "tr_xxx",
  "status": "needs_clarification",
  "reply": "发现两个张伟，请问是产品部张伟还是采购部张伟？",
  "ir": { "intent": "create_todo", "title": "项目会",
          "time": {"raw": "明天下午三点", "resolved": "2026-12-24T15:00:00+08:00"},
          "participants": ["张伟"], "location": "上地联想大厦",
          "auth_scope": "calendar:write" },
  "pending_id": "pa_xxx",
  "options": [{"contact_id": "c_z1", "label": "产品部张伟"},
              {"contact_id": "c_z2", "label": "采购部张伟"}],
  "preview": null
}
```

`/api/pending/{id}/confirm` 示例返回：

```json
{ "status": "executed", "trace_id": "tr_xxx",
  "result": {"type": "todo", "task_id": "tk_xxx", "title": "项目会",
             "time": "2026-12-24T15:00:00+08:00", "participants": "产品部张伟"} }
```

**Trace 约定**：每个用户消息一个 `trace_id`；确认/取消/重试沿用同一个 `trace_id`；span 的 `step` 取值见第 3 节；无 LLM 时 `model="rule-fallback"`、`prompt_version="rule-v1"`；有 LLM 时记录模型名与 prompt 版本（如 `intent_v1`）。

**LLM 职责边界**：LLM 只做意图/IR 抽取和邮件草稿文字生成；所有状态、权限、账号过滤、澄清、确认、写入、失效、ID、trace 由确定性代码完成。LLM 调用必须设 10-15s 超时，任何异常 → 规则兜底，不能阻塞验收。

**规则兜底必须覆盖这三句**（无 key 时演示用）：
- `明天下午三点和张伟开项目会，在上地联想大厦` → create_todo
- `以后我不吃辣` → remember_preference（直接写记忆，无需确认）
- `给张伟发邮件，说明天会议改到 4 点` → draft_email
（同义扩展可选；验收只要求命中这三句。）

---

## 6. 验收标准（P0，逐条验收；验收方式：页面手工 + 接口返回）

| ID | 验收项 | 通过标准 |
|---|---|---|
| AC-01 | 启动 | `uvicorn app.main:app --port 8000` 可启动；打开 `http://127.0.0.1:8000`，页面四区可见（对话 / IR / 记忆 / Trace）；默认账号 A；种子数据就绪 |
| AC-02 | 场景 1 IR + 澄清 | 输入场景 1 句：返回 `needs_clarification`，`options` 含「产品部张伟」「采购部张伟」；IR 含 intent=create_todo、time、participants、location；断言 tasks 和 memories 数量未增加 |
| AC-03 | 预览 + 确认写入 | 选产品部张伟：返回 `needs_confirmation` 预览（标题/时间/参与人/地点）；确认前 tasks 不存在；确认后 tasks +1、memory +1（source_type=chat）；trace 含 intent/contact_search/clarify/preview/confirm/execute/memory_write |
| AC-04 | 取消无副作用 | 重新执行场景 1 到预览后取消：tasks/memories 不增加，pending 变 `cancelled` |
| AC-05 | 偏好纠正 | 输入「以后我不吃辣」：新记忆 active（kind=preference, topic=饮食偏好）；`m_seed_like_spicy` 变 invalid、`invalid_reason=superseded_by`、`superseded_by`=新 id；召回「辣」只返回新记忆 |
| AC-06 | 来源撤销 | 对 `seed-src-001` 点「撤销来源」：该来源两条记忆均变 invalid、`invalid_reason=source_deleted`；记忆面板仍显示（可看到失效原因）；召回「复盘」不返回任何一条 |
| AC-07 | 账号隔离 | 切到 B 账号：列表与召回都看不到 A 的种子/新记忆；切回 A 后恢复；trace 的 account_id 正确 |
| AC-08 | 邮件草稿 | 场景 1 确认后输入场景 2 句：intent=draft_email、to=产品部张伟；正文含「改到 16:00」及会议信息；显示预览；确认前无发送记录；确认后 mock 发送成功且 email_drafts.status=`sent` |
| AC-09 | 失败重试 | 勾选「模拟发送失败一次」后确认邮件：trace 至少出现 1 次 `tool_call` error 和 1 次重试成功，最终 `sent`；不勾选时一次成功 |
| AC-10 | Trace 持久化 | 刷新页面后仍能看到最近 trace；spans 含 trace_id、step、status、latency_ms、model、prompt_version |
| AC-11 | 无 LLM 兜底 | 清空 `LLM_BASE_URL/LLM_API_KEY/LLM_MODEL` 重启：三个固定话术仍按 AC-02/03/05/08 通过（model=`rule-fallback`） |
| AC-12 | 重置 | 点「重置演示数据」：回到种子状态（`m_seed_like_spicy` active、`seed-src-001` 两条 active、tasks/email/pending/trace 清空），可重复演示 |
| AC-13 | 召回过滤 | 召回/列表按账号、active、时效过滤：`m_seed_expired`（已过期）不返回；invalid 记忆不返回；生效时间未到的可选 seed 不返回（如无则跳过该子项） |
| AC-14 | 幂等 | 对同一 pending 重复调用 confirm：只产生一条 task/一封邮件；返回已执行结果（或 `already_executed`），不重复写入 |

---

## 7. P1（时间富余再做，别影响 P0）

- `tests/acceptance_check.py`：自动调 API 检查 AC-02→AC-13 并打印 PASS/FAIL
- 「一键演示」按钮：自动串联场景 1→2→3（遇到澄清/确认自动选默认项）
- 单条记忆「撤销授权」按钮（`invalid_reason=revoked`）
- 聊天式「删掉上周三复盘会的来源」（intent=delete_source）
- pywebview 桌面窗口壳（Windows 加分项）
- 导出 Trace 为 JSON / 截图；README 里的 JD 对照表

---

## 8. 半天排期（建议）

| 时间 | 任务 | 里程碑 |
|---|---|---|
| 0:00–0:30 | 骨架 / 建表 / 种子 / reset / state API | 接口能返回种子数据 |
| 0:30–2:00 | MemorySDK + 意图/IR（LLM+兜底）+ 澄清/确认/执行 + trace | M1：curl 跑通 3 场景 |
| 2:00–3:00 | 单页 UI（四区 + 按钮 + 账号切换 + 召回测试 + 模拟失败开关 + 重置） | M2：页面完整演示 |
| 3:00–3:30 | 逐条跑 AC、修 bug | M3：P0 验收通过 |
| 3:30–4:00 | README、DEMO.md、录屏（3 分钟） | M4：可交付 |

---

## 9. 页面最小交互（P0）

- 顶部：账号下拉（A/B）、会话标识、重置演示数据按钮
- 对话区：消息列表 + 输入框 + 发送按钮；一键填入三个演示语料（可选：3 个快捷按钮）
- 待处理卡片：澄清时显示选项按钮；预览时显示「确认 / 取消」按钮；邮件场景显示「模拟发送失败一次」复选框
- IR 区：当前请求的 IR JSON / 关键字段
- 记忆区：当前账号全部记忆（active 绿色、invalid 灰色并显示 `invalid_reason`、来源、topic、时间）；「召回测试」输入框 + 搜索按钮；每条 source 提供「撤销来源」按钮
- Trace 区：时间线，显示 step、status（绿/红）、latency_ms、model/prompt_version；失败 span 高亮
- 所有按钮操作后自动刷新当前账号的 state

---

## 10. AI 开发规则（禁止跑偏）

1. **严格按本文件做 P0**；不要主动引入向量库、Docker、Node、K8s、多 Agent、真实 MCP 等未列组件。
2. 先让 **无 LLM 的规则路径** 全通，再接 LLM（LLM 失败必须无感降级）。
3. 所有写操作只在「确认」后发生；`cancel` 不能有副作用；同一 pending 的确认要幂等。
4. 记忆失效必须**保留历史行**，只改 status/invalid_reason，不物理删除。
5. 召回必须按账号 + active + 生效/过期过滤；禁止把 A 账号记忆泄露到 B。
6. 页面全中文；演示数据的名字、语句、按钮文案按本文件来（张伟、李娜、seed-src-001 等）。
7. 每次改完跑一遍三个场景；最终在 README 粘贴 AC-01~AC-14 的逐项验收结果（✅/❌+说明）。
8. 代码保持简单：单进程、本地 SQLite、无缓存中间件、无后台任务。

---

## 11. 交付物

1. `memory-assistant/` 可运行代码（`uvicorn app.main:app --port 8000` 启动）
2. `README.md`：启动方式、架构图（Mermaid 或 ASCII）、IR 示例、记忆字段与失效规则、接口说明、JD 对照、AC 验收结果
3. `DEMO.md`：3 分钟演示脚本（按本文件场景 1→2→3 顺序，写明每步输入/点击/预期画面）
4. 3 分钟录屏（mp4 或链接）
5. 可选的 `docs/failure-case.md`：复用异乡好居「否定房源被再次推荐」失败案例（18%→3%）的脱敏一页纸，直接对应 JD「欢迎附一个脱敏案例」

**演示顺序（写进 DEMO.md）**：场景 1（输入 → 选「产品部张伟」→ 确认）→ 场景 2（打开「模拟发送失败一次」→ 输入 → 确认 → 看 trace 重试）→ 场景 3（输入「以后我不吃辣」→ 看旧记忆失效 → 召回「辣」→ 撤销 `seed-src-001` 来源 → 切账号 B → 切回 A）。
