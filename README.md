# claude-p-memory：用 `claude -p` 聊天，但永远不被压缩、不失忆

> 一份讲清楚原理的教程 + 一套能直接跑的参考实现。
> 适合：用 Claude 订阅 + `claude -p` 给自己的 AI 伴侣/角色/助手当"嘴"，却被**上下文压缩**折磨的人。

---

## 目录

1. [问题：-p 为什么会"失忆"](#1-问题-p-为什么会失忆)
2. [核心思路：记忆不交给 Claude Code](#2-核心思路记忆不交给-claude-code)
3. [整体架构](#3-整体架构)
4. [一轮请求长什么样（以及为什么便宜）](#4-一轮请求长什么样以及为什么便宜)
5. [防失忆的七层](#5-防失忆的七层)
   - [① 原文永不删除](#-原文永不删除)
   - [② 锚定窗口 + 每条消息的时间戳](#-锚定窗口--每条消息的时间戳)
   - [③ 滚动分层摘要](#-滚动分层摘要)
   - [④ chunks 记忆块](#-chunks-记忆块)
   - [⑤ 混合检索：向量 + 关键词 + 热度](#-混合检索向量--关键词--热度)
   - [⑥ 热力系统：越常想起越好找](#-热力系统越常想起越好找)
   - [⑦ 记事卡：不能被压缩掉的事实和约定](#-记事卡不能被压缩掉的事实和约定)
6. [claude -p 网关是怎么做的](#6-claude--p-网关是怎么做的)
7. [快速开始](#7-快速开始)
8. [接进你自己的系统](#8-接进你自己的系统)
9. [调参](#9-调参)
10. [踩过的坑（真实事故 → 对应的设计）](#10-踩过的坑真实事故--对应的设计)
11. [安全与红线](#11-安全与红线)
12. [文件清单](#12-文件清单)

---

## 1. 问题：-p 为什么会"失忆"

常见做法是把 `claude -p` 当聊天后端，用 `--resume` / `--continue` 接着同一个 Claude Code 会话聊。聊久了会出现：

| 现象 | 原因 |
|---|---|
| 聊着聊着突然"断片"，前面的细节、原话、约好的事都没了 | 会话快满时 Claude Code **自动压缩（auto-compact）**：把整段历史换成一份摘要。这份摘要是为**写代码**设计的，不在乎"她说她周五三点看牙""我们约好一点前睡" |
| 压缩之后性格变了、语气不对了 | 人设、语气样本和早期互动一起被摘要掉了 |
| 问"我上次跟你说过什么"，它说"你没说过" | 原话已经不在上下文里，它也没有任何办法翻回去 |
| 越聊越贵/越慢，额度掉得飞快 | 会话越来越长，每轮都要带上；压缩本身也要花一次大请求 |
| 时间感错乱，分不清昨天今天 | 历史里没有时间信息，摘要里也只有"之前" |

根子只有一个：**记忆托管在 Claude Code 的会话里**，而那个会话的唯一生存策略是"满了就压缩"。

## 2. 核心思路：记忆不交给 Claude Code

把 `claude -p` 降级成一张**无状态的嘴**：

- **每一轮都起一个全新的 `claude -p` 进程**，`--no-session-persistence`，并设 `DISABLE_AUTO_COMPACT=1`。没有会话可以续，也就没有会话可以被压缩。
- **记忆全部存在你自己的数据库里**，每轮由你决定给模型看什么：人设、事实卡、分层摘要、最近的原文、这轮可能相关的旧记忆目录。
- 模型想要细节时，自己用 `recall` 工具去翻**原文**；摘要丢掉的东西，原文永远在。

一句话：**压缩只发生在"给模型看的摘要"上，从不发生在"记忆"上。**

## 3. 整体架构

```mermaid
flowchart LR
    U([用户]) -->|消息| APP
    subgraph APP[你的应用 / companion]
        DB[(SQLite<br/>messages 原文<br/>chunks 记忆块<br/>notes 记事卡<br/>sessions 摘要+锚点)]
        P[组装请求<br/>prompt.py]
        S[滚动摘要<br/>summarizer.py<br/>后台 便宜模型]
        R[recall / memo<br/>工具执行]
        M[维护任务<br/>maintain.py<br/>切块 · 热度结算 · 衰减]
    end
    P -->|Messages API 请求| GW
    subgraph GW[claude -p 网关 gateway/]
        E[claude_p.py<br/>每轮新进程]
        B[bridge_mcp.py<br/>工具桥]
    end
    E -->|stdin 一条 user 消息| C[[claude -p<br/>订阅额度]]
    C -->|调用工具| B -->|tool_use| R -->|tool_result| E
    DB --> P
    S --> DB
    M --> DB
    R --> DB
```

两个独立的部分，可以只用其中一个：

- **`gateway/`**：把 `claude -p` 包成一个 **Anthropic Messages API 兼容**的接口（`/claude-p/v1/messages`）。任何会调 Claude API 的程序，把地址换过来就能走订阅。
- **`companion/`**：记忆层。决定每轮给模型看什么，以及模型怎么翻旧账。

## 4. 一轮请求长什么样（以及为什么便宜）

```
┌──────────────────────────────────────────────────────────────┐
│ system ①  人设                                    [缓存]     │  几乎不变
│ system ②  【记事卡】+【本窗口早期对话摘要】       [缓存]     │  摘要推进时才变（约每 40 条一次）
├──────────────────────────────────────────────────────────────┤
│ 原文窗口：锚点之后的消息，每条用户消息带 [11-30 18:14]       │
│   ...                                                        │
│   倒数第二条  ←—— 缓存断点（之前的一切都命中缓存）           │
├──────────────────────────────────────────────────────────────┤
│ 最新一条用户消息：                                           │
│   [系统注入的实时上下文]                          [不缓存]   │
│     当前时间、她这几条是几点发的、距你上次说话隔了多久       │
│     【记忆目录】和当前话题相关的旧记忆标题（8 条左右）       │
│   [实时上下文结束]                                           │
│   她真正发来的话                                             │
└──────────────────────────────────────────────────────────────┘
```

**铁律：每轮都会变的东西，只能放在最后那个"实时上下文"块里。** 放进 system 或历史，整个前缀每轮都要重写缓存，额度和速度都会崩。

为什么这样能省：

- 人设、记事卡+摘要、历史原文都是**前缀稳定**的，连续聊天时每轮只新写入最后一小段。实测连续两轮：读缓存约 45K token、新写入约 1.5K。
- 摘要推进时只重写 system ② 之后的部分，人设和工具定义不动。
- 历史窗口是**锚定**的（见 ②），不会每轮滑一格把缓存打废。

## 5. 防失忆的七层

### ① 原文永不删除

`messages` 表存每一条消息，带发送时间，**写入后不再改**。摘要、chunks、目录都是从它派生出来的"索引"，原文一直在，`recall` 的逐字模式直接查它。

### ② 锚定窗口 + 每条消息的时间戳

[`companion/history.py`](companion/history.py)

```
messages:  1 2 3 ... 120 | 121 122 ... 160
                     ↑ compressed_up_to（锚点：已经折进摘要的最后一条）
给模型看的原文 = 锚点之后的消息（最多 120 条）
```

- **为什么不用"最近 N 条"**：滑动窗口每轮第一条都在变，前缀变了，缓存永远不命中。锚定窗口只在摘要推进（锚点前移）时变一次。
- **时间戳**：每条用户消息前加 `[MM-DD HH:MM]`，取自这一行自己的 `created_at`，永远不变，所以不破坏缓存。模型因此知道"她 18:14 说的""隔了一整天"。会变的时间信息（现在几点、隔了多久）走实时上下文块。

### ③ 滚动分层摘要

[`companion/summarizer.py`](companion/summarizer.py) · [`companion/summary_fit.py`](companion/summary_fit.py)

锚点之后攒够 40 条新消息，就在**后台**（不阻塞回复）用一个便宜模型（默认 DeepSeek，任何 OpenAI 兼容接口都行）把"除最新 30 条以外"的内容折进摘要，然后锚点前移。

按**真实日期**分层，越近越细：

| 层 | 输入（每条截取） | 输出 |
|---|---|---|
| 【今天】 | 当天全部，500 字/条 | 500–700 字，保留原话、数字、日程、承诺、身体状况 |
| 【昨天】 | 昨天全部，350 字/条 | 500–700 字，至少 2–3 处原话 |
| 【中期】 | 再往前 50 条，200 字/条 | 200–300 字 |
| 【早期】 | 再往前 50 条，100 字/条 | 80–120 字 |
| 【最早期】 | 剩下的，50 字/条 | 40–60 字 |

几个决定成败的细节（每一条都是真事故换来的，见第 10 节）：

1. **上一版摘要一起送进去接力**，并把里面的"今天/昨天"换成绝对日期（`〔2026-11-30 当天〕`）。聊得多的一天光"今天"就占满输入上限，没有接力的话昨天和更早的内容会整段消失。
2. **原文已经覆盖到的日子，从旧摘要里删掉那天**再送进去。否则旧摘要里写错的东西会被一轮轮抄下去。
3. **给摘要模型看的每一行都带日期** `[11-30 18:14]`，只给 `[18:14]` 的话它会把昨晚的事写进"今天"。
4. **存下来的标题带日期**（`【今天·2026-11-30】`），过了午夜依然正确。
5. **超长不砍尾巴**。摘要模型大约 97% 的时候不听字数要求。旧做法砍尾巴，丢的恰恰是最新的部分。现在：超长的层先让它按"最多 N 条事件"重写一次；还超，就**从最老的层开始**裁，【今天】保留最新部分。
6. 反"空洞概括"规则：禁止"聊了日常""讨论了 xx""有亲密时刻"，必须写出具体内容。

### ④ chunks 记忆块

[`companion/chunks.py`](companion/chunks.py)

摘要是会遗忘细节的（这是它的本职）。chunks 是**不会遗忘的那一半**：

- 每个会话里每 **10 条连续消息**切成一个 chunk，存**原文**（每条截 200 字），可选：一句话标题（目录用）、向量。
- 由 `python -m companion.maintain chunks` 定时生成（cron 每 10 分钟）。只切满 10 条的块，正在进行的对话不会被从中间切开。
- **按区间覆盖判断哪些消息还没切**（不是"最大 id 之后"）：所以中途失败、删掉的块、老会话的尾巴都会被自动补上。

于是不管摘要被重写了多少轮，"11 月 1 号那家面馆叫什么"永远可以从 chunk 里原样翻出来。

### ⑤ 混合检索：向量 + 关键词 + 热度

[`companion/search.py`](companion/search.py) · [`companion/bm25.py`](companion/bm25.py) · [`companion/recall.py`](companion/recall.py)

```
          ┌─ 向量（意思相近）  bge-small-zh，cos > 0.3        ─┐
query ────┤                                                   ├─ RRF 排名融合 × 热度权重(0.8~1.0) + 置顶 +0.15
          └─ BM25（关键词）    二字切分 + jieba 长词，倒排索引 ─┘
             ↓
          去掉"已经原样在上下文里"的块 · 可按日期过滤
```

- **为什么要两路**：向量擅长"说的是同一件事"，但会漏人名、店名、数字、昵称；关键词正好补上。用 **RRF（按名次融合）** 而不是分数相加，两路分数量纲不同也不会互相淹没。
- **关键词分词**：纯 jieba 会把"叫小满"切成一个词，搜"小满"就搜不到。这里用"二字切分 + jieba 三字以上长词"，名字不会漏，长词又提高精度。常见虚词（的、了、吗……）不参与打分。
- **先过滤再打分**：已经在原文窗口里的块不参与归一化，否则它们会把真正的旧记忆挤出去。
- 向量是可选的：没装 `sentence-transformers` 时只走关键词，也能用。

检索有两个入口，规则不同——**"目录白送，细节自取"**：

| | 什么时候 | 给什么 | 热度 |
|---|---|---|---|
| **记忆目录** `search.catalog()` | 每轮自动，用最近 4 条消息当查询 | 只有日期+一行标题，约 150 token，放实时上下文块 | 不升温，只记一次"被想起" |
| **`recall` 工具** | 模型自己决定调用 | **原文**，带日期 | 取用即升温 |

`recall` 有两种模式，`auto` 时两路都查：

- **semantic**：上面的混合检索，返回 chunk 原文。
- **verbatim（逐字）**：直接在全部 `messages` 里找原话。多个关键词用空格隔开，任一命中即入围；分数 = 命中词的**稀有度（idf）之和**，用户本人说的话 ×1.5；同一段对话只取一条，返回时带前后各 2 条上下文，命中句标 ◀。专门回答"她当时到底怎么说的"。

还有一句写进工具描述里、非常重要的话：

> **翻不到不等于她没说过。** 开口说"你没说过"之前必须先 recall，换几组关键词还是没有，只能说"我没翻到，你再跟我讲一遍"。

没有这句，模型会在检索漏掉时理直气壮地指责用户撒谎。检索服务本身挂了的时候，也要明确告诉模型"这次没检索成"，而不是返回空结果。

### ⑥ 热力系统：越常想起越好找

[`companion/heat.py`](companion/heat.py)

每个 chunk 有一个热度 `heat`（初始 1.0，范围 0.05～3.0）：

| 事件 | 变化 | 说明 |
|---|---|---|
| 被 `recall` 取用（主动想起） | +0.3 | **同一条每天最多升一次** |
| 出现在记忆目录里（被动想起） | 记一笔 `daily_hits` | 每天结算：+0.08 × min(次数, 3) |
| 每天 | × 0.98 | 不低于 0.05（永不归零，留复活的可能） |
| 置顶 `pinned` | 不衰减，排序 +0.15 | |

热度只影响排名（×0.8～×1.0），**不会让任何记忆消失**——一条冷记忆只要关键词对得上，照样排第一。

"每天最多升一次"是吃过亏才加的：一次争吵里模型反复翻到同两段不相关的旧对话，一晚上把它们顶到上限 3.0，真正有答案的那段还是 1.0。**被翻得多 ≠ 更重要。**

定时任务（每天一次，先结算再衰减）：

```bash
python -m companion.maintain daily
```

### ⑦ 记事卡：不能被压缩掉的事实和约定

[`companion/fact_card.py`](companion/fact_card.py)

摘要是日记，记的是"最近发生了什么"。但有一类信息不是事件，是**状态**：体重、用药、课表、过敏、"我们约好一点前睡"。交给摘要，它们活几天就被压没了，然后模型开始说"你没告诉过我"。

所以给模型一个 `memo` 工具，让它**当场自己记**：

- `fact`：关于对方的长期事实；`promise`：两人之间的约定。
- 事实变了不改旧条目：`add` 时填 `replaces=旧编号`，旧的标记为"被取代"留档。
- 约定兑现/作废用 `close`。
- 卡上所有有效条目**每轮都渲染进 system ②**（和摘要同一块），不额外占缓存断点；同样的数据永远渲染出同样的字。

---

## 6. claude -p 网关是怎么做的

[`gateway/claude_p.py`](gateway/claude_p.py) · [`gateway/bridge_mcp.py`](gateway/bridge_mcp.py)

### 每轮起一个干净的 claude

```bash
claude --print \
  --input-format stream-json --output-format stream-json --verbose --include-partial-messages \
  --model opus --effort high \
  --system-prompt-file system.md \     # 整张替换 Claude Code 的默认系统提示（不是 append）
  --tools "" \                         # 不要内置工具（Bash/Read/Edit…），省几千 token
  --setting-sources "" \               # 不读 settings / CLAUDE.md
  --strict-mcp-config --mcp-config mcp.json \   # 只挂我们自己的工具桥
  --disable-slash-commands \
  --no-session-persistence \           # 不落会话文件 —— 没有会话，就没有压缩
  --permission-mode dontAsk
```

子进程环境用**白名单**构造：`DISABLE_AUTO_COMPACT=1`、`CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`、`ENABLE_PROMPT_CACHING_1H=1`，并且**永远不带 `ANTHROPIC_API_KEY`**（带上它会悄悄改走 API 计费）。工作目录是一个空目录。

### 请求是怎么喂进去的

- `system` 第 1 块（人设）→ `--system-prompt-file`。
- `system` 第 2 块起（记事卡、摘要）→ 包在 `<system_context>` 里，放在用户消息最前面。这样摘要推进只重写它之后的部分，**人设和工具定义的缓存不受影响**。
- 历史消息 → 摊平成**一条** user 消息里的若干块：`<msg from="user">…</msg>`、`<msg from="assistant">…</msg>`，最新一条不加标签。系统提示里附一段说明，告诉模型这些标签是什么。
- 思考块丢弃；历史里的工具调用/结果变成文字；图片原样保留（超过 stdin 上限时从最老的开始换成"[图片已省略]"）。

### 缓存断点：只能留一个

Anthropic API 最多 4 个缓存断点，**claude 自己会用掉 3 个**（工具+身份、系统提示、最后一块）。所以调用方的断点只能留**最新的那一个**（历史锚），再多一个就是 400 错误。这也是为什么摘要块不单独打断点。

### 工具怎么"借道"

claude 进程里的工具调用要回到你的应用里执行（因为 recall 要查你的数据库）：

```mermaid
sequenceDiagram
    participant A as 你的应用
    participant G as 网关 claude_p.py
    participant C as claude -p 进程
    participant B as bridge_mcp.py
    A->>G: POST /v1/messages (历史 + tools)
    G->>C: 起进程，stdin 写入一条 user 消息
    C->>B: tools/call recall {query}
    B->>G: POST /_bridge/call (turn id + 一次性 token)
    G-->>A: 流结束：tool_use + stop_reason=tool_use（claude 进程挂起等待）
    A->>A: 执行 recall（查自己的库）
    A->>G: POST /v1/messages（同一请求 + tool_result）
    G->>B: 按 tool_use id 找到挂起的进程，交回结果
    B->>C: tools/call 的返回值
    C-->>G: 继续生成
    G-->>A: 最终回复
```

对调用方来说，这和调官方 API 的工具循环**一模一样**。如果挂起的进程已经不在了（重启、超时），后续请求会被当成新的一轮，工具调用摊平成文字继续。

### 其它保护

| 机制 | 作用 |
|---|---|
| **缓存保温** | 主聊天空闲 50 分钟时，用同一前缀发一个"只回一个点"的请求，续上 1 小时缓存；最多连续 8 次（约 7.5 小时）后放手 |
| **额度用完回落** | 订阅 5 小时/每周窗口用完时（从 `rate_limit_event` 得知），同一请求直接转发给你配置的普通 API（`CLAUDE_P_FALLBACK_*`） |
| **上下文过长重试** | 报 prompt too long 时，丢掉最老的一半历史重试一次 |
| **工具循环守卫** | 一轮里工具调用太多、claude 自己的上下文涨到 85% 时，结束这个进程，从你的应用（已压缩的）历史重新起 |
| **并发上限** | 同时最多 4 个 claude 进程 |
| **只认本机** | 只接受 127.0.0.1 的请求，带反代头（X-Forwarded-For / X-Real-IP）的一律拒绝，还要 access key；工具桥每轮一个随机 token |

---

## 7. 快速开始

需要：Python 3.10+，Node 版 Claude Code（`claude --version` 能跑），Claude 订阅。

```bash
git clone <this repo> && cd claude-p-memory
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# 可选：中文分词更准
pip install jieba
# 可选：语义检索（会下载约 100MB 模型）
pip install sentence-transformers
```

**1）登录订阅（只做一次）**

```bash
claude setup-token
```

把打印出来的长效 token 存到 `data/claude_p/oauth_token`（权限 600）。注意它可能被终端折成几行，粘贴时拼成一行。

**2）启动网关**

```bash
python gateway/server.py
```

首次启动会生成 `data/claude_p/access.key`。

**3）配置摘要模型（可选但强烈建议）**

```bash
export SUMMARY_API_KEY=sk-...          # 任意 OpenAI 兼容接口
export SUMMARY_API_URL=https://api.deepseek.com/chat/completions
export SUMMARY_MODEL=deepseek-chat
```

不配也能聊，只是摘要不会推进（原文窗口会一直保留最近 120 条）。

**4）写人设，开聊**

```bash
cp persona.example.md persona.md && export COMPANION_PERSONA=persona.md
export COMPANION_USER=她 COMPANION_AI=小A
python -m companion.chat
```

**5）挂定时任务**

```cron
*/10 * * * *  cd /path/to/claude-p-memory && .venv/bin/python -m companion.maintain chunks
10 4 * * *    cd /path/to/claude-p-memory && .venv/bin/python -m companion.maintain daily
```

**跑测试**（不消耗订阅额度：端到端测试用真的 `claude -p` 进程，但上游指向本地的假 API）

```bash
pip install pytest && pytest -q
```

## 8. 接进你自己的系统

**只想换掉 API、省钱**：只用 `gateway/`。把你程序里的 Claude 接口地址改成

```
base url: http://127.0.0.1:8787/claude-p/v1
api key : data/claude_p/access.key 的内容
model   : opus / sonnet / haiku / 完整 id，可加 @low|medium|high|xhigh|max 指定思考强度
```

流式、非流式、工具调用都兼容。但注意：**你的程序每轮发多少历史，claude 就看多少**——网关只解决"不会被 Claude Code 压缩"，要解决"历史太长怎么办"，就需要下面的记忆层。

**已经有自己的聊天后端**：照搬 `companion/` 里的几个原则即可，不一定要用这份代码：

1. 原文全存，永远不删。
2. 历史用锚定窗口，不用滑动窗口。
3. 每条用户消息带它自己的发送时间。
4. 摘要后台推进、分层、按日期、接力、按层裁剪。
5. 原文切块建索引，给模型一个能翻原文的 recall 工具（语义 + 逐字）。
6. 每轮附一份"记忆目录"，让模型知道有什么可以翻。
7. 长期事实和约定单独存，每轮都给。
8. 每轮会变的东西只放最后的实时上下文块。

## 9. 调参

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `COMPANION_WINDOW_MAX` | 120 | 原文窗口最多多少条 |
| `COMPANION_SUMMARY_EVERY` | 40 | 锚点后攒多少条新消息推进一次摘要 |
| `COMPANION_KEEP_RECENT` | 30 | 推进时保留最新多少条不折进摘要 |
| `COMPANION_CHUNK_SIZE` | 10 | 每个记忆块多少条消息 |
| `COMPANION_EMBED_MODEL` | `BAAI/bge-small-zh-v1.5` | 设为空字符串则只用关键词检索 |
| `COMPANION_SYNONYMS` | `data/synonyms.json` | 查询同义词扩展，如 `[["猫","猫猫","咪"]]` |
| `COMPANION_MODEL` | `opus@high` | 主聊天模型 |
| `CLAUDE_P_KEEPALIVE` | 1 | 缓存保温开关 |
| `CLAUDE_P_FALLBACK_URL/KEY/MODEL` | 空 | 订阅额度用完时转发到的 API |
| `CLAUDE_P_MAX_PROCS` | 4 | 同时运行的 claude 进程数 |

热度参数在 `companion/heat.py` 顶部，摘要分层和字数在 `companion/summarizer.py` / `summary_fit.py`。

## 10. 踩过的坑（真实事故 → 对应的设计）

| 事故 | 原因 | 现在的做法 |
|---|---|---|
| 摘要只剩"今天"，昨天和更早全没了 | 一天聊 1500 多条，取数上限全被今天占满；且摘要超长时直接砍尾巴 | 旧摘要接力；超长按层裁，从最老的开始 |
| 昨晚的事被写进"今天"，今晚的反而丢了 | 给摘要模型的每行只有 `[HH:MM]` | 每行带 `[MM-DD HH:MM]`，提示词要求按日期归层 |
| 模型一口咬定"你没说过"，其实说过 | 逐字检索把整句当一个子串 LIKE，多个关键词永远 0 命中；检索漏了它就当没有 | 按词拆开、idf 打分；工具描述写明"翻不到≠没说过" |
| 搜"小满"搜不到"叫小满" | jieba 把它切成一个词 | 关键词索引用二字切分 + jieba 长词 |
| 错误的旧记忆被顶到最热，正确的那段一直冷着 | 每次 recall 命中都 +0.3，一晚上反复翻 | 同一条每天最多升温一次；翻目录不升温 |
| 每次摘要推进，人设也要重写缓存 | 网关把多块 system 拼成一整段系统提示 | 只有第 1 块进系统提示，其余作为 `<system_context>` 放消息开头 |
| 缓存几乎从不命中 | 历史用"最近 N 条"滑动窗口 | 锚定窗口 |
| 加了第二个缓存断点就 400 | claude 自己已占 3 个 | 调用方只保留最新一个 |
| 摘要请求老超时，摘要长时间不推进 | 非流式生成要 13–22 秒，读超时只给了 15 秒 | 读超时放宽到 60 秒；失败后退避重试 |
| 身体数据这类长期事实说了好几次，还是"你没告诉过我" | 这类状态只活在每日摘要里，几天就被压没 | 记事卡 `memo`，每轮都给 |

## 11. 安全与红线

- 网关**只能给你自己用**。它花的是你的订阅额度；不要把它暴露到公网，不要分享给别人用。
- 网关只认本机回环请求，经过反向代理（带 `X-Forwarded-For`/`X-Real-IP`）的请求一律拒绝。
- `data/` 目录里有 OAuth token、access key 和全部聊天记录，**不要提交到 git**（`.gitignore` 已排除）。
- 子进程环境不继承 `ANTHROPIC_API_KEY`，避免意外走 API 计费。
- 请遵守 Anthropic 的使用条款。

## 12. 文件清单

```
gateway/
  claude_p.py        claude -p → Messages API 兼容接口（每轮新进程、工具挂起/续接、保温、回落、守卫）
  bridge_mcp.py      stdio MCP 工具桥（纯标准库）
  server.py          启动网关（127.0.0.1:8787）
companion/
  config.py          所有可调参数
  db.py              表结构：messages / sessions / chunks / notes / daily_hits
  history.py         锚定窗口 + 时间戳 + "已在上下文里"的分界
  summarizer.py      滚动分层摘要（后台）
  summary_fit.py     摘要按层缩写/裁剪、接力、日期标题
  chunks.py          记忆块（区间覆盖、可选向量和标题）
  bm25.py            关键词倒排索引（二字切分 + jieba 长词、停用词、同义词）
  search.py          混合检索（向量 + BM25 + RRF + 热度）与每轮记忆目录
  heat.py            热度：主动升温 / 被动结算 / 每日衰减 / 置顶
  recall.py          recall 工具（语义 + 逐字 idf）
  fact_card.py       记事卡 + memo 工具
  prompt.py          组装一轮请求（system 两块 / 窗口 / 缓存断点 / 实时上下文）
  chat.py            一轮对话 + 工具循环；终端聊天入口
  maintain.py        定时任务：切块、热度结算与衰减
tests/
  test_memory.py     记忆层单元测试
  test_gateway.py    网关单元测试 + 真 claude -p 端到端（假上游，不耗额度）
  mock_anthropic.py  脚本化的假 Anthropic API
```

## License

MIT
