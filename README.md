# 记忆小助手 MVP

本机运行、单页可演示的「个人记忆助手」最小闭环：

**自然语言 → 任务 IR → 歧义澄清 → 预览确认 → 执行（待办 / 邮件草稿）→ 记忆写入 / 纠正 / 失效 → Trace 可查**

围绕 JD 最难回答的三个问题设计：**记忆怎么受控、任务怎么可靠执行、出错怎么追溯**。
无需 LLM API Key 即可完整演示（规则兜底）；配置后自动切到 LLM 抽取，任何异常无感降级。

- 规划文档：`记忆小助手-MVP规划.md`（需求唯一来源）
- 实现方案：`记忆小助手-实现规划.md`（设计决策与关键代码）
- 演示脚本：`DEMO.md`（3 分钟，场景 1 → 2 → 3）

---

## 1. 启动方式

环境：Python 3.11+（已在 3.14 验证），无需 Node / Docker。

```bash
pip install -r requirements.txt
uvicorn app.main:app --port 8000
# 打开 http://127.0.0.1:8000
```

可选：配置 LLM（OpenAI 兼容接口，`/chat/completions`）。不配置或调用失败时自动走规则兜底，不影响演示。

```bash
export LLM_BASE_URL=https://api.example.com/v1
export LLM_API_KEY=sk-xxx
export LLM_MODEL=your-model
```

Windows（Git Bash）下若控制台中文乱码，在命令前加 `PYTHONIOENCODING=utf-8`。

页面四区：**对话**（含快捷语料 ①②③④、澄清 / 预览卡片、分步演示控制条）、**IR**（当前请求的 IR JSON + 执行步骤）、**记忆**（按来源分组、召回测试、撤销来源 / 撤销授权）、**Trace**（时间线、失败高亮、导出 JSON）。顶部可切换账号 A / B、分步演示、重置演示数据。

### 自动化验收

```bash
python tests/acceptance_check.py                                  # 进程内直接调应用（含 LLM 模拟，50 项）
python tests/acceptance_check.py --url http://127.0.0.1:8000      # 对运行中的服务发 HTTP（45 项）
```

每项打印 `PASS / FAIL`，结束自动重置演示数据，有失败则退出码非 0。

---

## 2. 架构

```mermaid
flowchart LR
    subgraph browser[浏览器]
        UI["static/index.html<br/>对话 / IR / 记忆 / Trace 四区<br/>原生 JS + Fetch"]
    end
    subgraph server[FastAPI 单进程]
        MAIN["main.py<br/>路由 + 请求体校验"]
        ACT["actions.py<br/>澄清 → 预览 → 确认 → 执行"]
        INT["intent.py<br/>LLM 抽取 / 规则兜底 → IR"]
        SDK["memory_sdk.py<br/>MemorySDK 适配层"]
        TR["trace.py<br/>Span 记录"]
    end
    DB[("SQLite<br/>data/memory_assistant.db")]
    LLM["LLM<br/>OpenAI 兼容接口（可选）"]

    UI -- "/api/*" --> MAIN --> ACT
    ACT -- "extract / generate_email" --> INT
    INT -- "超时 12s" --> LLM
    LLM -. "任何异常" .-> INT
    INT -- "规则兜底" --> ACT
    ACT --> SDK --> DB
    ACT --> TR --> DB
```

| 文件 | 职责 |
|---|---|
| `app/main.py` | FastAPI 路由、Pydantic 请求体、静态页面、生命周期内建表 |
| `app/db.py` | 建表（`SCHEMA`）、种子数据（`seed`）、重置（`reset`）、每次操作新建连接的 `db()` 上下文 |
| `app/intent.py` | 意图 + IR 抽取：LLM（`extract`）与规则（`rule_extract`）共用确定性后处理 `finalize`；中文时间解析；邮件模板 |
| `app/actions.py` | 对话主流程：同名澄清、预览、确认 / 取消、幂等、mock 发邮件与重试、记忆写入 / 纠正 / 失效、Trace span |
| `app/memory_sdk.py` | `MemorySDK` 适配层：write / recall / supersede_topic / invalidate_source / revoke |
| `app/trace.py` | `new_trace_id`、`Span`（上下文管理器，ok / fail / close）、`list_traces` 按 trace 聚合 |
| `static/index.html` | 单页 UI，全部中文 |
| `tests/acceptance_check.py` | AC-01 ~ AC-14 + LLM 降级 + P1 功能的自动化检查 |

**LLM 职责边界**：LLM 只做意图 / IR 抽取和邮件草稿文字生成；状态、权限、账号过滤、澄清、确认、写入、失效、ID、Trace 全部由确定性代码完成。LLM 调用超时 12s，任何异常（超时 / 网络 / 鉴权 / JSON 非法 / 未知 intent）→ 规则兜底。

---

## 3. 任务 IR 与执行流程

### IR 示例（场景 1 的真实返回，`model=rule-fallback`）

```json
{
  "trace_id": "tr_482c70e11957",
  "status": "needs_clarification",
  "reply": "发现 2 个「张伟」，请问是产品部张伟还是采购部张伟？",
  "ir": {
    "intent": "create_todo",
    "title": "项目会",
    "time": {"raw": "明天下午三点", "resolved": "2026-12-24T15:00:00+08:00"},
    "participants": ["张伟"],
    "location": "上地联想大厦",
    "auth_scope": "calendar:write"
  },
  "pending_id": "pa_4a8c0bbb62",
  "options": [
    {"contact_id": "c_z1", "label": "产品部张伟", "name": "张伟", "department": "产品部", "email": "zhangwei@prod.example"},
    {"contact_id": "c_z2", "label": "采购部张伟", "name": "张伟", "department": "采购部", "email": "zhangwei@procurement.example"}
  ],
  "preview": null
}
```

`intent` 取值：`create_todo`（待办 / 日程）、`draft_email`（邮件草稿）、`remember_preference`（记住偏好）、`delete_source`（撤销来源，P1）、`unknown`。
`auth_scope` 固定 `calendar:write`，预览时展示给用户；没有 `auth_scope` 的操作不会执行。

### 状态机

```
用户消息 ──► IR ──► 联系人唯一？──否──► needs_clarification（选项）
                          │                    │ 用户选择
                          是                   ▼
                          ▼               needs_confirmation（预览）
                needs_confirmation        │
                  （标题/时间/参与人/地点）  │ 确认            │ 取消
                          │                ▼                 ▼
                          │            executed          cancelled
                          └────────────►（写 tasks / email_drafts / memories）
```

- **澄清阶段、预览阶段都不写任务、不写记忆**；只有 `confirm` 才产生副作用，`cancel` 零副作用。
- 澄清 / 预览 / 确认 / 取消 / 重试共用同一个 `trace_id`；同一 session 发新消息会自动取消未处理的 pending（Trace 记 `confirm / auto_cancel`）。
- **幂等**：同一 pending 重复确认返回 `already_executed`（已取消则 `already_cancelled`），不会写第二份任务或邮件。
- 同一 session 中已执行过的操作里选过的同名联系人会被记住：场景 2「给张伟发邮件」直接沿用场景 1 选中的产品部张伟，不再重复澄清。
- 「模拟发送失败一次」：第一次 `tool_call` 失败（Trace 标红），自动重试 `tool_retry` 一次成功，最终 `email_drafts.status=sent`。

---

## 4. 记忆模型与失效规则

### 字段（表 `memories`）

| 字段 | 说明 |
|---|---|
| `id` | `m_` + 10 位随机 hex；种子数据 `m_seed_*` |
| `account_id` | 所属账号，召回 / 列表 / 失效都按账号隔离 |
| `content` | 记忆内容；偏好统一为「用户……」陈述句 |
| `kind` | `preference`（偏好）/ `fact`（事实）/ `event`（事件） |
| `topic` | 偏好主题（饮食偏好 / 出行偏好 / 工作偏好 / 沟通偏好 / 其他）；**同 topic 的偏好用于纠正** |
| `source_type` | `chat`（对话消息）/ `file` / `screenshot` / `seed` |
| `source_ref` | 来源唯一标识：对话消息用 `msg_xxx`，文件用 `seed-src-001` 等 |
| `permission_scope` | 权限范围，默认 `user:default` |
| `effective_at` / `expires_at` | 生效时间 / 过期时间（ISO 8601，`+08:00`）；过期后不可召回 |
| `status` | `active` / `invalid` |
| `invalid_reason` | 失效原因：`superseded_by` / `source_deleted` / `revoked` |
| `superseded_by` | 被哪条新记忆替代（偏好纠正时填新记忆 id） |
| `version`、`created_at`、`updated_at` | 版本与时间戳 |

### 召回规则（`POST /api/memories/recall`）

只返回同时满足以下条件的记忆：

1. `account_id` 等于当前账号；
2. `status = active`；
3. `effective_at ≤ now`；
4. `expires_at` 为空，或 `expires_at > now`。

查询词按空白 / 标点切分，对 `content` 与 `topic` 做 `LIKE` 匹配，多个词取交集（AND）。

### 失效规则（只改状态，**保留历史行，不物理删除**）

| 触发 | 行为 | `invalid_reason` |
|---|---|---|
| 用户纠正偏好（`以后我不吃辣`） | 写入新 preference；同账号、同 topic 的旧有效偏好全部失效，`superseded_by` 指向新 id | `superseded_by` |
| 「撤销来源」（页面按钮）或对话「删掉上周三复盘会的来源」 | 该 `source_ref` 下所有 active 记忆失效；对话方式先预览确认再执行 | `source_deleted` |
| 单条记忆「撤销授权」（页面按钮） | 仅该条失效 | `revoked` |

---

## 5. 接口

| 方法 | 路径 | 请求体 | 响应要点 |
|---|---|---|---|
| GET | `/` | - | `static/index.html` |
| GET | `/api/health` | - | `{ok: true}` |
| GET | `/api/llm-status` | - | `{available, model}`：LLM 是否已配置 |
| GET | `/api/state?account_id=A&session_id=demo` | - | accounts、contacts、memories（含 invalid）、tasks、email_drafts、messages、pending、traces |
| POST | `/api/chat` | `{session_id, account_id, message}` | `trace_id`、`status`（needs_clarification / needs_confirmation / done / error）、`reply`、`ir`、`pending_id`、`options`、`preview`、`model` |
| POST | `/api/pending/{id}/option` | `{contact_id, account_id?}` | 选澄清选项后返回 `status=needs_confirmation` + `preview`（同一 `trace_id`） |
| POST | `/api/pending/{id}/confirm` | `{decision:"confirm"\|"cancel", simulate_failure:false, account_id?}` | `executed` + `result`；或 `cancelled`；重复调用返回 `already_executed` / `already_cancelled` |
| POST | `/api/memories/recall` | `{account_id, query}` | 按第 4 节规则过滤后的记忆数组 |
| POST | `/api/sources/invalidate` | `{account_id, source_ref, reason:"source_deleted"}` | `{invalidated: n}`；只改该来源下 active 记忆 |
| POST | `/api/memories/{id}/revoke` | `{account_id}` | `{invalidated: 1}`；`invalid_reason=revoked` |
| POST | `/api/demo/reset` | - | 恢复种子数据（清空 tasks / email_drafts / pending / trace / messages） |
| GET | `/api/traces?account_id=A&limit=50` | - | 按 `trace_id` 聚合的 spans（最近在前），每条含 `status`、`steps`、`summary` |

### Trace 约定

每个用户消息一个 `trace_id`；澄清、确认、取消、重试沿用同一个。`trace_spans` 每行：`trace_id, step, name, status, latency_ms, model, prompt_version, input_summary, output_summary, error`。无 LLM 时 `model=rule-fallback`、`prompt_version=rule-v1`；有 LLM 时记录模型名与 `intent_v1`。

| step | 写入时机 | 备注 |
|---|---|---|
| `intent` | 收到消息、抽取意图 | 记录 model / prompt_version 与耗时 |
| `ir` | IR 规整完成 | `output_summary` 为 IR JSON |
| `contact_search` | 按姓名找联系人 | 唯一直接解析；多个进入澄清 |
| `memory_search` | 偏好纠正 / 撤销来源前查已有记忆 | 同 topic 旧偏好 / 同来源记忆 |
| `clarify` | 返回澄清选项（`name=contact`）/ 用户选中（`name=user_select`） | |
| `preview` | 生成预览 | `name` = create_todo / draft_email / delete_source |
| `confirm` | 用户确认（`confirm`）/ 取消（`cancel`）/ 新消息自动取消（`auto_cancel`） | |
| `tool_call` | mock 发送邮件 | `simulate_failure` 时 `status=error` |
| `tool_retry` | 自动重试一次 | 成功则继续执行 |
| `execute` | 真正写入 tasks / email_drafts / 失效来源 | |
| `memory_write` | 写入新记忆 | 任务确认后写一条 event 记忆 |
| `memory_invalidate` | 旧偏好失效 / 来源失效 / 撤销授权 | `output_summary` 记录哪条被失效、被谁替代 |

页面「导出 JSON」下载当前 Trace 列表。

---

## 6. 种子数据

- 账号：`A / 默认账号`、`B / 工作账号`
- 联系人（A）：`c_z1` 张伟 / 产品部、`c_z2` 张伟 / 采购部、`c_l1` 李娜 / 人事部；（B）：`c_b1` 张伟 / 销售部、`c_b2` 王强 / 行政部
- 记忆（A）：`m_seed_like_spicy`（用户喜欢吃辣，preference，饮食偏好，`seed-src-002`）、`m_seed_review_1`（上周三和李娜开了复盘会，event，`seed-src-001`）、`m_seed_review_2`（复盘会结论：周五前提交报告，fact，`seed-src-001`）、`m_seed_expired`（已过期，`seed-src-003`，用于证明过期不召回）
- 记忆（B）：`m_seed_b_travel`（B 账号专用：出差偏好高铁，`seed-src-b1`）
- tasks / email_drafts / messages / pending_actions / trace_spans 初始为空；点「重置演示数据」或调 `POST /api/demo/reset` 恢复。

---

## 7. JD 对照

| JD 关注点 | 本 Demo 的回答 | 对应实现 |
|---|---|---|
| 记忆怎么受控 | 写入有来源（`source_type` + `source_ref`），失效有原因（`superseded_by` / `source_deleted` / `revoked`），历史行保留不删除；按账号、权限范围、生效 / 过期时间过滤召回 | `memory_sdk.py`、第 4 节 |
| 任务怎么可靠执行 | LLM 只产出 IR；同名联系人先澄清；所有写操作先预览、确认后才执行；取消零副作用；重复确认幂等；授权范围显式展示 | `actions.py`、`pending_actions` 表 |
| 出错怎么追溯 | 每条消息一个 `trace_id`，每一步（意图 / IR / 搜人 / 澄清 / 预览 / 确认 / 工具调用 / 重试 / 执行 / 写记忆）记录状态、耗时、模型 / prompt 版本；失败 span 标红，可导出 JSON | `trace.py`、Trace 区 |
| LLM 工程化 | 超时 12s；超时 / 网络 / 鉴权 / 非法 JSON 全部无感降级到规则兜底；prompt 版本化（`intent_v1` / `rule-v1`）；自动化测试覆盖降级路径 | `intent.py`、`tests/acceptance_check.py` |
| Agent 工作流 | 抽取 → 确定性后处理（中文时间解析、默认值）→ 澄清 → 预览 → 确认 → 执行 → 记忆，单进程本地闭环 | `actions.py` |
| 前端与交付 | 单页原生 HTML/CSS/JS，无构建链；分步演示（每步点「下一步」，带看点提示）；自动化验收脚本 | `static/index.html`、`tests/` |

---

## 8. 验收结果（AC-01 ~ AC-14）

验收方式：页面手工 + `tests/acceptance_check.py`（进程内 50 项、HTTP 45 项，全部 PASS）。

| ID | 验收项 | 结果 | 说明 |
|---|---|---|---|
| AC-01 | 启动 | ✅ | `uvicorn app.main:app --port 8000` 启动，页面四区可见，默认账号 A，种子数据就绪 |
| AC-02 | 场景 1 IR + 澄清 | ✅ | 返回 `needs_clarification`，选项含产品部张伟 / 采购部张伟；IR 含 intent / time（`明天下午三点` → 明天 15:00 ISO）/ participants / location；tasks、memories 数量不变 |
| AC-03 | 预览 + 确认写入 | ✅ | 选 `c_z1` 后返回预览；确认前 tasks 不存在；确认后 tasks +1、memories +1（source_type=chat）；trace 含 intent → contact_search → clarify → preview → confirm → execute → memory_write |
| AC-04 | 取消无副作用 | ✅ | 重新走到预览后取消：tasks / memories 不增加，pending 变 `cancelled` |
| AC-05 | 偏好纠正 | ✅ | 「以后我不吃辣」写入 active preference（饮食偏好）；`m_seed_like_spicy` 变 invalid、`invalid_reason=superseded_by`、`superseded_by`=新 id；召回「辣」只返回新记忆 |
| AC-06 | 来源撤销 | ✅ | 对 `seed-src-001` 撤销来源：两条记忆均 invalid（`source_deleted`）；面板仍显示并标注失效原因；召回「复盘」为空 |
| AC-07 | 账号隔离 | ✅ | 切到 B：列表与召回只见 B 的种子记忆；切回 A 恢复；trace 的 account_id 正确 |
| AC-08 | 邮件草稿 | ✅ | 场景 1 确认后输入场景 2 句：intent=draft_email，沿用已选的产品部张伟，不重复澄清；正文含「明天」「会议改到 16:00」「上地联想大厦」；确认前无发送记录，确认后 `status=sent` |
| AC-09 | 失败重试 | ✅ | 勾选「模拟发送失败一次」：trace 出现 `tool_call` error + `tool_retry` ok，最终 `sent`；不勾选一次成功 |
| AC-10 | Trace 持久化 | ✅ | trace 写入 SQLite，刷新后仍可查；spans 含 trace_id、step、status、latency_ms、model、prompt_version |
| AC-11 | 无 LLM 兜底 | ✅ | 未配置 LLM：三句固定话术全部由规则命中，`model=rule-fallback`；配置 LLM 后的合法返回 / 超时 / 非法 JSON 三种情况亦有自动化检查 |
| AC-12 | 重置 | ✅ | 重置后回到种子状态（`m_seed_like_spicy` 与 `seed-src-001` 两条 active，tasks / email / pending / trace 清空），可重复演示 |
| AC-13 | 召回过滤 | ✅ | `m_seed_expired` 不返回；invalid 记忆不返回；按账号过滤 |
| AC-14 | 幂等 | ✅ | 同一 pending 重复 confirm：只产生一条 task / 一封邮件，返回 `already_executed` |

### P1 完成情况

| 项 | 状态 | 说明 |
|---|---|---|
| `tests/acceptance_check.py` | ✅ | AC-02 ~ AC-14 + LLM 降级 + P1 功能，两种运行模式 |
| 一键演示按钮 | ✅（已升级为分步演示） | 点「▶ 分步演示」自动重置为种子数据并开始；对话区顶部控制条显示第几步与看点，每点一次「下一步」执行一个动作，共 7 步串完场景 1 → 2 → 3 |
| 单条记忆「撤销授权」 | ✅ | `invalid_reason=revoked` |
| 聊天式「删掉上周三复盘会的来源」 | ✅ | `intent=delete_source`，先预览确认再失效 |
| 导出 Trace 为 JSON | ✅ | Trace 区「导出 JSON」 |
| pywebview 桌面窗口壳 | ⬜ 未做 | 不影响 P0，可按需补 |
| `docs/failure-case.md` | ⬜ 未做 | 可选交付物 |

---

## 9. 已知限制

- 不真发邮件、不接真实日历 / 通讯录 / MemorySDK，均为本地 mock。
- 规则兜底只保证命中规划中的三句固定话术与少量同义表达；其余语句由 LLM 处理或归为 `unknown`。
- 时区固定为 `+08:00`（Asia/Shanghai），时间以 ISO 8601 字符串存储；未使用 `zoneinfo`（Windows 缺 IANA 时区库）。
- 单进程、本地 SQLite，无缓存中间件、无后台任务。
