# coding-usage-card

飞书签名卡上的 AI 用量。它把本机 ZCode、Codex 和 Claude Code 的 token 用量、近 7 天的 git 代码增删行汇总起来，显示在飞书个人签名的下方；本机菜单栏另有一个闪电图标，点开是图表页。

同事打开我的飞书资料卡时，签名下面会多出这样一行：

```
Last 7 days: 1.92B tokens · code +24,473/-6,506 lines
```

这是 2026-11-26 的示例值，每次有人看到卡片时现算。

入口：

- **签名卡**：全英文的一行标题，内容是近 7 天的 tokens 合计数和代码增删行数，给同事看。
- **菜单栏图标**（可选）：macOS 菜单栏常驻今日 tokens，右键是只放图表里没有的内容的菜单，见「菜单栏图标」一节。配好控制台地址并导入登录态后，还能显示 GLM 网关的账面余额、已用额度和盯着的几个模型的实时可用性，见「GLM 网关额度」一节。
- **图表页**：左键点菜单栏图标弹出来的页面，看各个模型用了多少 token——今日用量、每天乘以模型的柱状图、模型排行；配了网关额度的话，合计行右端还有 GLM 网关的已用额度和账面余额，「今日」里还有今天用掉了多少额度；模型排行和「今天的模型」每行还有该模型在网关花了多少美元（走网关的才有），「今日」里还有盯着的几个模型近 5 分钟、近 60 分钟的可用性。见「图表页」一节。

2026-11-28 之前还有一个对局域网开放的网页面板，内容都并进图表页了，面板去掉了。

> **English**: A macOS menu-bar icon and a one-screen chart of how many tokens you use in ZCode, Codex and Claude Code, broken down by model, plus an optional Feishu (Lark) signature card with your 7-day total. Everything is computed from local files; nothing leaves your Mac except that one line of text — and, if you opt in, read-only requests for your balance, per-model spend and model availability on the GLM API gateway's own console. Install with `bash install.sh`.

左键点菜单栏图标，弹出来的就是这张图表页（外观跟随系统，截图是深色）：

![图表页](docs/chart.png)

文中的图是 Mermaid，GitHub、GitLab、Obsidian 能直接显示，VS Code 需要装 Mermaid 预览插件。

## 安装

要求 macOS 和 Python 3.9 以上。菜单栏图标另需 SwiftBar，签名卡另需一个飞书企业自建应用，这两样都是可选的。

```bash
git clone https://github.com/1378496782/coding-usage-card.git && cd coding-usage-card
bash install.sh            # 菜单栏图标 + 图表页，一路回车即可
bash install.sh --feishu   # 连飞书签名卡一起
```

`install.sh` 做这几件事：建虚拟环境；把插件脚本放进 SwiftBar 的插件目录（目录从 SwiftBar 的设置里读）；把图表服务登记到 launchd；选了 `--feishu` 的，再装飞书 SDK、生成 `.env`、登记签名卡服务。最后它会自己检查图表页通不通。

- 服务名按用户名生成：`com.<用户名>.coding-usage-card.server` 和 `.feishu`，配置文件在 `~/Library/LaunchAgents/`。
- 重复运行是安全的，等于按仓库当前的内容把插件脚本和服务配置更新一遍。
- 卸载用 `bash install.sh --uninstall`。它只卸自己装的东西，`.venv`、`.env`、`logs` 和仓库不动；控制台的登录态文件（`.cache/gateway-session.json`）会一并删掉。
- 不想被提问加 `--yes`；不想让它自动探测目录，用 `--dir` 和 `--plugin-dir` 指定。

签名卡那一步除了凭证，还要去飞书开放平台配一个应用，逐步的做法见「自己配一张签名卡」。

## 整体架构

```mermaid
flowchart TB
    Colleague["👤 同事的飞书客户端"]
    Feishu["☁️ 飞书服务器"]
    Web["🌐 浮层里的网页<br/>或本机的浏览器"]

    subgraph Mac["本机，两个进程由 launchd 常驻"]
        Preview["⚙️ feishu_link_preview.py<br/>飞书链接预览回调"]
        Panel["⚙️ server.py 的图表服务<br/>只监听 127.0.0.1:8787"]
        Collect["⚡ server.py 的采集<br/>collect() 给签名卡<br/>collect_usage() 给图表页<br/>各缓存 60 秒"]
    end

    subgraph Data["本机数据，全部只读"]
        ZCode[("💾 ZCode 用量库<br/>~/.zcode/cli/db/db.sqlite")]
        Codex["📁 Codex 会话文件<br/>~/.codex 下的 *.jsonl"]
        Claude["📁 Claude Code 记录<br/>~/.claude 下的 *.jsonl<br/>桌面版的 *.ndjson 清单"]
        Git["🌳 git 仓库<br/>~/Projects、工作树、<br/>草稿区"]
    end

    Colleague -->|"打开资料卡"| Feishu
    Feishu <-->|"WebSocket 长连接<br/>推事件，回标题"| Preview
    Web -->|"HTTP GET /chart、/data.json、/static/、/skins<br/>POST /skin，只应答本机"| Panel
    Preview -->|"import"| Collect
    Panel -->|"调用"| Collect
    Collect -->|"调用次数、tokens、模型"| ZCode
    Collect -->|"每次请求的 tokens、模型"| Codex
    Collect -->|"每次请求、每次调用的<br/>tokens、模型"| Claude
    Collect -->|"提交数、增删行"| Git

    classDef feishu fill:#FFD8A8,stroke:#333,stroke-width:2px,color:#000
    classDef service fill:#90EE90,stroke:#333,stroke-width:2px,color:darkgreen
    classDef store fill:#E6E6FA,stroke:#333,stroke-width:2px,color:darkblue
    classDef viewer fill:#87CEEB,stroke:#333,stroke-width:2px,color:darkblue
    class Colleague,Feishu feishu
    class Preview,Panel,Collect service
    class ZCode,Codex,Claude,Git store
    class Web viewer
```

这张图里有四个设计上的取舍：

1. **签名里的链接只是个触发器。** 飞书不去抓这个网址，卡上的字是本机服务通过长连接主动回给飞书的。所以本机不需要公网地址，也不用把任何端口开到外网。
2. **数据只在本机读。** 所有数据源都是以只读方式打开的，离开本机的只有回给飞书的那一行标题。网关上的数（额度、按模型的金额、模型可用性）是唯一的例外，而且要配了登录态才会发生：`gateway.py` 拿登录态去请求控制台的接口，只读，请求里除了登录态不带别的数据，见「GLM 网关额度」。
3. **两个进程，一份代码。** `feishu_link_preview.py` 直接 `import server`，复用它的 `get_data()`。但两个进程各持有一份 60 秒缓存，改了代码两个都要重启。代码增删行数是例外，它缓存半小时并落在文件里，两个进程共用。
4. **图表服务只听本机。** 端口 8787 只绑定 `127.0.0.1`，别的机器连不上。菜单栏图标自己算数，不经过这个服务，所以它停了只影响左键弹出的图表页，签名卡和图标上的数字都不受影响。

## 签名卡那一行是怎么出来的

```mermaid
sequenceDiagram
    autonumber
    actor Colleague as 👤 同事
    participant Feishu as ☁️ 飞书服务器
    participant Preview as ⚙️ 预览回调进程
    participant Sources as 💾 本机数据源

    Colleague ->> Feishu: 打开我的资料卡
    Feishu -) Preview: 长连接推送 url.preview.get
    activate Preview
    alt 60 秒缓存未过期
        Preview ->> Preview: get_data() 直接用上次结果
    else 缓存已过期
        Preview ->> Sources: collect()
        activate Sources
        Sources -->> Preview: 采集结果
        deactivate Sources
    end
    Preview -->> Feishu: 返回那一行标题
    deactivate Preview
    Feishu -->> Colleague: 在签名下方显示
```

对照上图：

1. 我在飞书签名里放一个链接。
2. 同事打开我的资料卡。飞书要为签名里的链接生成预览，把 `url.preview.get` 事件推给应用。
3. 本机的 `feishu_link_preview.py` 收到事件。这条连接是本机启动时主动向飞书发起的 WebSocket 长连接，断线由 SDK 自动重连。
4. 处理函数 `on_url_preview` 调 `get_data()`。距上次采集不超过 60 秒就用内存里的结果，超过才跑一次 `collect()`。
5. 用结果拼出标题，放进回调响应的 `inline.i18n_title` 返回。`zh_cn` 和 `en_us` 两个键填的是同一句，因为查看者的客户端语言不确定。
6. 飞书把这一行显示在签名下方。

几个细节：

- **出错时**：`get_data()` 抛异常，标题换成 `Usage service unavailable (异常类型)`，回调照常返回，飞书那边不会等到超时。
- **时间要求**：代码注释里按“飞书要求 3 秒内返回”设计。缓存没过期时回调只读内存；过期后的第一次回调要现场采集，2026-11-28 实测 `collect()` 约 0.3 秒（代码行数走半小时的缓存）。仓库很多或 git 卡顿时有超过的可能。
- **回调不看网址**：代码不检查事件里的 URL，任何链接都会得到同样的标题。签名里写哪个域名，取决于飞书开放平台上给应用配的链接预览规则，那部分配置在飞书后台，做法见「自己配一张签名卡」。

## 自己配一张签名卡

这一节给拿到仓库、也想要签名卡的人。它比图标和图表多两样东西：一个飞书企业自建应用，和一台常开着的 Mac。

先说清三个前提：

- **一个用处对应一台 Mac、一个应用。** 数字是从这台 Mac 上的本地文件算出来的，回调也必须回到这台 Mac。两个人共用一个应用是不行的：飞书的长连接是集群模式，同一个应用连了几个客户端，每条请求只随机发给其中一个，你们会看到对方的数字。
- **每人要有一条自己的链接。** 卡片是飞书为“签名里的链接”生成的，链接的域名要事先登记在应用里；同一企业内，不同应用登记的规则不能有交集。所以同事之间不能都登记同一个域名，得各用各的：不同的子域名，或者不重叠的路径。
- **只有同一企业、而且在应用可用范围内的人能看到。** 它是企业自建应用，外部联系人看不到。Mac 睡眠或断网的时候，别人看到的签名下面没有这一行。

链接指向的页面不需要存在。卡片上的字不是从网页来的，是本机的服务回给飞书的。但别人点了会打开它，最好指向一个说得过去的页面。

飞书开放平台这边，在 open.feishu.cn/app 里操作：

1. 创建一个**企业自建应用**。
2. **应用能力 → 添加应用能力**，添加**链接预览**。
3. 在**凭证与基础信息**里拿到 App ID 和 App Secret。
4. 在**链接预览**页里**添加 URL 规则**，填签名里要放的那个链接的 `域名[:端口][/路径]`。不带 `https://`，域名不能是 IP，最多配 10 条。
5. 先别动**事件与回调**。飞书保存长连接设置时，要求本机已经有连上的客户端，所以先回本机把服务跑起来：

   ```bash
   bash install.sh --feishu     # 第一次运行会生成 .env，签名卡服务先不登记
   # 打开 .env，把 LARK_APP_ID、LARK_APP_SECRET 填成第 3 步拿到的两个值
   bash install.sh --feishu     # 再跑一次，这次登记签名卡服务，它会连上飞书
   tail logs/preview.log        # 出现 connected to wss:// 就是连上了
   ```

6. 本机连上之后，回到飞书后台的**事件与回调 → 回调配置**，编辑订阅方式，选**使用长连接接收事件**，保存；然后订阅**拉取链接预览数据（url.preview.get）**这个回调。
7. **创建版本并发布**。只有正式版支持链接预览；有的企业设了审批，要等管理员通过。**可用范围**要包含会看到你签名的人。

最后把第 4 步登记的那个链接填进飞书的个性签名，打开自己的资料卡，或者请一位同事看你的资料卡。

卡上那一行的格式写在 `feishu_link_preview.py` 里：`Last 7 days: {近 7 天 tokens} tokens · code +{新增行}/-{删除行} lines`。要改就改那里，改完用「运行与维护」里的命令重启签名卡服务。

## 数据从哪来，怎么算

签名卡只要一个数：近 7 天合计。`collect()` 把三路数据按北京时间的自然日归好，再加起来：

```mermaid
flowchart TD
    Start(["collect() 开始"]) --> QU["💾📁 读三个工具近 7 天的用量<br/>ZCode 用量库、Codex 会话文件、Claude Code 记录"]
    Start --> QG["🌳 跑 git log"]

    QU -->|"每条用量归到某一天"| Days["每天的调用数和 tokens<br/>三个工具都有"]
    Days -->|"7 天相加"| Week["近 7 天合计 week<br/>调用数、tokens"]
    QG -->|"按天统计"| GitStat["每天的提交数<br/>新增行、删除行"]
    GitStat -->|"只数这 7 天，相加"| Week
    Week --> Out(["写进缓存，保留 60 秒"])

    classDef source fill:#E6E6FA,stroke:#333,stroke-width:2px,color:darkblue
    classDef result fill:#90EE90,stroke:#333,stroke-width:2px,color:darkgreen
    classDef terminal fill:#87CEEB,stroke:#333,stroke-width:2px,color:darkblue
    class QU,QG source
    class Days,GitStat,Week result
    class Start,Out terminal
```

| 结果 | 含什么 | 时间窗口 |
|---|---|---|
| 近 7 天合计 `week` | 三个工具的调用次数和 tokens，加上 git 的提交数和增删行 | 今天和前 6 个自然日，北京时间零点换天 |

这套“按天、按工具”的采集和图表页是同一个函数。图表页只是把窗口放宽到 30 天，再多按模型拆一层，见「按模型怎么分」。菜单栏图标上的今日 tokens 也从这里来，只取最近两天。

各项口径：

- **tokens**：三个工具算法一致，都是输入（含缓存命中的部分）加输出。ZCode 把用量库的 `input_tokens` 和 `output_tokens` 相加（`computed_total_tokens` 列恒等于这个和，2026-11-26 核对全表 14637 行都成立）；Codex 把会话文件里的 `input_tokens` 和 `output_tokens` 相加（恒等于 `total_tokens`，2026-11-27 核对全部 1714 条都成立）；Claude Code 要把非缓存输入、缓存写、缓存读、输出四项相加，见「Claude Code 用量怎么读」。按近 7 天的数据，三者缓存命中的输入都占九成以上，数字的大头是重复读到的上下文，不是新生成的内容。
- **“近 7 天”**：按“今天和前 6 个自然日”，北京时间零点换天。git 用 `--since "7 days ago"` 取数，即现在往前 168 小时，日期按系统时区标；取回来之后只数落在这 7 个自然日里的提交。
- **git 的范围**：找仓库看四处，每处最多看 4 层。四处是 `~/Projects`、Codex 的工作树 `~/.codex/worktrees`、ZCode 的工作树 `~/.zcode/worktrees`、ZCode 的草稿区 `~/.zcode/workspace`。4 层限制的是仓库根目录的位置，仓库找到之后，里面多深的文件提交了都算。工作树的 `.git` 是个文件，提交记录在主仓库里，所以顺着它找到主仓库再统计，主仓库在 `~/Projects` 之外也不会漏。同一仓库有多个工作树只算一次。统计所有分支，不分作者，二进制文件不计行数。
- **ZCode 用量库**：`~/.zcode/cli/db/db.sqlite` 的 `model_usage` 表，一条记录对应一次模型请求。以只读方式打开；`started_at` 是毫秒时间戳，加 8 小时后取日期。
- **缓存**：进程内存里的一个字典，保留 60 秒。没有加锁，两个请求同时撞上过期时最多各算一遍，结果一样。
- **代码行数的缓存**：`git_daily()` 把结果存在 `.cache/git-stats.json` 里，半小时内直接用，签名卡和菜单栏图标两个进程共用这一份。

## Codex 用量怎么读

```mermaid
flowchart TD
    A(["逐个打开 Codex 会话文件 *.jsonl"]) --> B["窗口开始后有写入？"]
    B -->|"没有"| Skip["不读这个文件"]
    B -->|"有"| L["逐行读取"]
    L --> C["这一行含 token_usage_record？"]
    C -->|"不含"| Next["看下一行"]
    C -->|"含"| D["JSON 解析成功，<br/>且类型确实是它？"]
    D -->|"否"| Next
    D -->|"是"| E["北京时间下在 7 天窗口内，且没重复？"]
    E -->|"否"| Next
    E -->|"是"| F["计入当天<br/>请求次数加 1，tokens 累加"]
    F --> Next
    Next --> C

    classDef decision fill:#FFE66D,stroke:#333,stroke-width:2px,color:#000
    classDef action fill:#90EE90,stroke:#333,stroke-width:2px,color:darkgreen
    classDef terminal fill:#87CEEB,stroke:#333,stroke-width:2px,color:darkblue
    classDef skipped fill:#FFB6C1,stroke:#DC143C,stroke-width:2px,color:#000
    class B,C,D,E decision
    class L,F,Next action
    class A terminal
    class Skip skipped
```

Codex 把每个会话写成一个 JSONL 文件，一行一个事件：

- 进行中的会话：`~/.codex/sessions/<年>/<月>/<日>/rollout-*.jsonl`
- 归档的会话：`~/.codex/archived_sessions/`

每次模型请求会追加一行用量记录。下面节选自真实文件，省略了线程等字段：

```json
{"timestamp": "2026-11-26T08:35:01.426Z", "type": "token_usage_record",
 "payload": {"response_id": "…",
             "usage": {"input_tokens": 33039, "cached_input_tokens": 0,
                       "output_tokens": 266, "reasoning_output_tokens": 0,
                       "total_tokens": 33305}}}
```

`codex_daily()` 读这些文件的步骤，对应上图：

1. **先筛文件。** 修改时间早于窗口开始（留 2 分钟余量）的文件不读。会话文件会越积越多，这样不用碰很久没动过的那些。
2. **再粗筛行。** 只对含 `token_usage_record` 字样的行做 JSON 解析。字样是在字节上找的，不先解码整个文件。
3. **确认类型。** 解析出来的 `type` 必须正好是 `token_usage_record`，防止别的内容里恰好带着这个词。
4. **换算并去重。** 文件里的 `timestamp` 是 UTC，加 8 小时后归到北京时间的日期，早于窗口的不算。`response_id` 记进集合，同一次请求出现两行也只算一次。
5. **计入。** 当天的请求次数加 1，tokens 加上 `usage.total_tokens`。

两个要注意的地方：

- **不用 `token_count` 事件。** 同一个文件里还有 `token_count` 事件，带着“本次用量”，看起来更省事。但同一次请求的“本次用量”会被重复上报，全部相加会虚高，2026-11-26 实测是 176.6M，而逐条相加是 173.3M。所以只认 `token_usage_record`。
- **读不出就跳过。** 单行解析失败只跳过那一行，文件末尾可能正在写入。读文件或取字段出错，就放弃这个文件剩下的部分。函数本身不抛异常，不会拖垮另外两路数据。

## Claude Code 用量怎么读

Claude Code 的用量记在两个地方，读法不同，由 `claude_daily()` 合并。两处记的是不同的调用：2026-11-27 核对，当天两处的时间戳没有一条重合，所以直接相加。

**命令行版**：`~/.claude/projects/<项目>/<会话>.jsonl`，由 `claude_cli_items()` 读。

1. **先筛文件。** 和 Codex 一样，修改时间早于窗口开始（留 2 分钟余量）的不读。
2. **只认带用量的 assistant 行。** 先看这一行含不含 `"type":"assistant"` 字样，含才解析成 JSON，再确认 `type` 确实是 `assistant`，最后取 `message.usage`。
3. **按 `message.id` 去重。** 一次请求输出了几个内容块就写几行，各行的用量基本相同。按 ID 全局去重，各行不一致时取总量最大的那行。2026-11-27 实测：不去重是 1775 行，去重后是 511 个请求。
4. **四项相加。** Anthropic 的 `input_tokens` 不含缓存，总量是 `input_tokens`、`cache_creation_input_tokens`、`cache_read_input_tokens`、`output_tokens` 四项之和，这才和 ZCode、Codex 同口径。用量为 0 的是出错请求，不计入。
5. **子代理也算。** `isSidechain` 为真的请求同样是真实用量。

**桌面版的 Code 模式**：不往上面那个目录写，而是每天写一份用量清单，由 `claude_desktop_items()` 读。路径是 `~/Library/Application Support/Claude-3p/local-agent-mode-sessions/<组织>/<空间>/usage-ledger/<日期>.ndjson`，旧版桌面应用的目录名是 `Claude` 而不是 `Claude-3p`，两个都会找。

清单一行是一步操作，这一步里的调用按模型列在 `models` 里，每个模型条目算作一次调用。清单里也混着 Cowork 会话（`surface` 是 `cowork`），不计入。`cacheWrite5mTokens`、`cacheWrite1hTokens` 是 `cacheWriteTokens` 的细分，不再加。

和别处核对的结果：2026-11-27 用 codeburn 0.9.28 独立算了一遍，命令行版在 11-27 之前的每一天 token 都一致。当天两边算法的请求数不一样，少的都是用量为 0 的那些，我们不计，它计。当天加上桌面版后相差 0.7%，来自两边的取舍不同：桌面版同时有清单和会话记录，我们只读清单，codeburn 以会话记录为主、清单补漏。清单是应用自己记的总账，覆盖最全。

## 按模型怎么分

图表页的重点是各个模型用了多少。签名卡不看这一层，`collect()` 只把三个工具按天的数相加。

`usage_daily()` 采近 30 天，每条用量都带着模型名，再合成两张表：

```python
u = server.usage_daily()
u["days"]        # 30 个日期，升序，最后一个是今天（北京时间）
u["tools"]       # ["ZCode", "Codex", "Claude Code"]
u["usage"]["Codex"]["2026-11-26"]              # [调用数, 非缓存输入, 缓存读, 缓存写, 输出]
u["models"]["GLM-5.4"]["ZCode"]["2026-11-26"]  # 同一种结构，多一层工具
```

模型名从哪来：

| 工具 | 模型名取自 | 注意 |
|---|---|---|
| ZCode | 用量库的 `model_id`，取最后一段 | 有几条老记录存成了“提供方/模型”的样子 |
| Codex | 用量记录前面最近的一条 `turn_context` 里的 `payload.model` | 用量记录本身不带模型名。前面没有 `turn_context` 的算没有模型名 |
| Claude Code 命令行版 | `message.model` | |
| Claude 桌面版 | 清单里 `models` 的键 | |

归并在 `group_by_model()` 里做：模型名不分大小写，`glm-5.4` 和 `GLM-5.4` 算同一个，显示时用先出现的写法；没有模型名的记在 `(未知)` 下。同一个模型被几个工具都用过，在它下面按工具分开。所有模型的数加起来等于所有工具的数，逐天相等，`tests/test_usage.py` 里有这条断言。

和 codeburn 0.9.28 的独立结果核对过（2026-11-27，11-01 到 11-26）：16 组“工具 × 模型”里，ZCode 的 5 组和 Claude Code 的 7 组 token 完全一致，Codex 的 3 组里 1 组一致、2 组相差不到 0.2%。剩下那一组是 ZCode 里 3 条没有模型名、用量为 0 的老记录，图表页不列用量为 0 的模型。

## 数字怎么显示

- **token 单位**：`server.py` 的 `fmt_tokens`。不足 1000M 按百万显示，如 `999.9M`；满 1000M 换算成十亿，保留两位，如 `1.55B`。签名标题和菜单栏图标共用它；图表页里是页面自己的一套写法，规则相同。
- **签名标题**：`Last 7 days: {近 7 天 tokens} tokens · code +{新增行}/-{删除行} lines`。
- **图表页**：口径和上面完全一样，另外按模型分开，见「按模型怎么分」。

## 四类 token

`/data.json` 把每个工具、每个模型每天的 token 拆成四类，四类相加就是签名卡上的那个合计：

| 类别 | 含义 |
|---|---|
| 非缓存输入 | 这次请求新读进来、没命中缓存的部分 |
| 缓存读 | 从缓存里读到的上下文 |
| 缓存写 | 写进缓存的部分 |
| 输出 | 模型生成的内容，含推理 token |

三个工具的原始记录记法不同，`server.py` 统一成这四类：

- **ZCode**：`input_tokens` 已经把缓存读写算在里面，所以非缓存输入 = `input_tokens` − `cache_read_input_tokens` − `cache_creation_input_tokens`。2026-11-27 核对全表 15091 行，`input_tokens` 始终不小于两项缓存之和，`computed_total_tokens` 恒等于 `input_tokens + output_tokens`。
- **Codex**：同理，非缓存输入 = `input_tokens` − `cached_input_tokens` − `cache_write_input_tokens`。2026-11-27 核对全部 1714 条记录，`total_tokens` 恒等于 `input_tokens + output_tokens`。
- **Claude Code**：本来就是这四类，直接相加。

和 codeburn 0.9.28 的独立结果核对过（2026-11-27）：按北京时间、今天以前的日子，Codex 5 天、Claude Code 8 天、ZCode 23 天逐天对上。有两处归类不同，但合计一样：codeburn 把 Codex 的缓存写大多算进普通输入；ZCode 它按请求的完成时间归天，本项目按开始时间，跨午夜的请求会落在不同的日子。

## 图表页

长什么样就是开头那张截图。`chart.html` 由 `server.py` 这个服务提供，图用开源的 [Apache ECharts](https://echarts.apache.org/) 画，脚本放在 `static/echarts.min.js`，不联网取。数据来自 `/data.json`，内容是 `server.py` 的 `usage_daily()` 采的近 30 天（结构见「按模型怎么分」），以及 `quota_now()` 给的控制台额度（配了才有，见「GLM 网关额度」）。

页面铺满它能拿到的那块区域，多大多小都跟着变，不出滚动条：浮层里网页区域是 1280×760，区域变小时图变矮、两个列表各少列几行。

- **今日**（左栏）：今天的 token 合计，底下拿所选区间里前几天的日均做个参照。配了网关额度时，参照下面还有一行「GLM 网关额度 · 今日已用」，是控制台按北京时间算的今天用掉的美元数，鼠标停上去看说明；再往下是「模型可用性」那张表（见下一条）。最后是今天的模型，从多到少，右边是 token 数：走网关的模型，token 数后面跟它今天在网关花了多少美元，占比挪到条下面的小字里；没走网关的后面是占比。一个模型被几个工具都用过时，小字后面每个工具一个色点，各占多少写在鼠标悬停的提示里。
- **一行合计**：所选区间的 token 合计。配了网关额度时，这一行的右端显示 GLM 网关控制台的已用额度和账面余额，是累计的美元数，和这里按天算的 token 不是一个口径；鼠标停上去看它更新于什么时候，超过 10 分钟没更新就把时刻直接写出来。页面窄于 840px 时这一块不显示。
- **模型可用性**（「今日」里的一张表）：配了网关时出现。盯着的几个模型一行一个，右边两列是近 5 分钟、近 60 分钟的可用性，低于 75% 标红，和控制台「模型实时指标」页是同一条线；那个窗口里没有请求的写 —。统计的是整个用户组所有成员的请求，不只是你自己的。这次没拿到新的时整张表的数变灰，抬头里写明是几点的数。盯哪几个模型见「GLM 网关额度」里的 `WATCH_MODELS`。
- **每天的 token 用量**（中间）：堆叠柱状图，一种颜色是一个模型：蓝的都是 ZCode 里用的，紫的是 Codex，黄的是 Claude Code，同一个工具下的几个模型用深浅分开。柱子顶上标当天的合计；近 7 天时柱子底下写两行，月-日下面标周几，近 30 天只写月-日。默认“按模型”，可以切成“按工具”；区间可选近 7 天或近 30 天。鼠标停在某一天上，显示日期和周几、当天各分项的数和占比。模型超过 8 个时，其余并成“其他”。
- **模型排行**（右栏）：按 token 从多到少，条的长短按第一名算，右边是 token 数和占比；一个模型被几个工具都用过时，条下面的小字后面每个工具一个色点，各占多少写在鼠标悬停的提示里。切到“按工具”时，每个工具下面接着列出它最常用的 4 个模型，颜色和“按模型”视图里一致。走网关的模型，行右端是 token 数和它在这段区间里在网关花了多少美元，占比挪到条下面的小字里，鼠标停上去看结算请求数和失败次数；“其他”那行是里面几个模型加起来的。切到“按工具”时，工具下面列的模型也带金额（token 数、金额、占比并排），工具自己那行不带——它的用量里混着没走网关的模型，加起来不是完整的金额。金额是网关按你的账号记的，口径见「GLM 网关额度」。

页面跟随系统的深色或浅色外观。数据在浮层打开时刷新一次，开着的时候每 60 秒一次，关着的时候不请求。可用性每 30 秒就算旧了，页面每分钟来取数时服务会在后台顺带换一次，不等它查完。

**浮层每次打开，页面都会从零重新加载。** 这是 SwiftBar 的做法：它的网页视图每次显示都重新加载地址（`SwiftBar/UI/WebView.swift` 里的 `updateNSView` 直接调 `load`，最新主干也是这样），改不了。所以页面是按“每次打开都是冷加载”来优化的：

- **数据接口永远不等人。** `usage_daily()` 把上一次算好的结果立刻给出去；缓存过了 60 秒就在后台重算，服务启动时也先在后台算好一次。响应里的 `stale` 说明这是不是上一次的数，`updated` 是数据算出来的时刻。页面看到 `stale` 为真时先画旧数、右上角写“更新中…”，过 1.2 秒再取一次新的。2026-11-28 实测（无头 Chrome，隔很久再打开）：内容出现的时间从约 0.9 秒降到约 0.09 秒，之前那 0.8 秒几乎全是在等服务器重算。
- **骨架先画出来。** 画图库用 `defer` 加载，页面脚本是模块脚本，都不挡着 HTML 先渲染。
- **静态文件走浏览器缓存。** 文件带 `Last-Modified` 和 `Cache-Control`：画图库一天之内直接用缓存（换库要同步改 `chart.html` 里地址后面的 `?v=`），页面本身每次都确认一下变没变，没变回 304。`/data.json` 里带着 `chart.html` 的版本号（修改时间加大小），页面发现它变了就重新加载自己，所以改了页面之后，下次打开浮层就是新的。服务只监听 `127.0.0.1`，别的机器连不上；`/chart`、`/data.json`、`/static/`、`/skins` 另外只应答来自 `127.0.0.1` 的请求，用别的地址访问返回 403，这是第二道保险，万一以后改回对外监听，按天按模型的明细也不会跟着出去。

图表页有两个打开方式：左键点菜单栏图标（见下一节），或者用浏览器打开 `http://127.0.0.1:8787/chart`。

## 皮肤

图表页右上角有个按钮，写着现在这套皮肤的名字。点一下在它下面展开一个下拉，里面一套皮肤一行，点哪套换哪套；最底下是一根「背景」滑杆，往右拖卡片更透、模糊更淡，背景图越来越清楚（左边的「淡」是卡片不透明、带一层模糊；右边的「浓」是卡片只剩一成五、不模糊，整幅图看得清，字靠一圈卡片色的光晕和图分开），拖着的时候先看效果，松手才记下来。换的是配色、背景图，以及图表里三个工具的色阶；数字、布局、盯着的模型和金额都不变。选了哪套、背景拖到多浓记在 `.cache/skin.json` 里，下次打开还是这样，菜单栏标题最前面的图标也跟着换（见下一节）。

| 皮肤 | 深浅 | 菜单栏图标 |
|---|---|---|
| 跟随系统 | 跟着系统，没有背景图 | ⚡ `:bolt.fill:` |
| 篮球 · 乔丹、篮球 · 科比、篮球 · 球场 | 跟着系统，深色、浅色各一张背景图 | 🏀 `:basketball:` |
| 第五人格 · 角色、第五人格 · 庄园 | 固定深色，系统是浅色时也是深色 | 🎭 `:theatermasks:` |

有背景图的皮肤，背景图是整幅清晰的场面图，卡片盖在上面；滑杆调的就是这层卡片有多透、多模糊。「今日」那一栏只有上半截有卡片，下半截一直是清楚的，图从那里露出来。「跟随系统」没有背景图，下拉里就没有这根滑杆。

**加一套皮肤就是加一个目录**，不用改代码，也不用重启，下一次打开浮层就能点到：

   ```
   skins/<id>/skin.json     这套皮肤叫什么、用什么颜色、哪张背景图
   skins/<id>/bg-light.jpg  浅色外观下的背景图（可以不要）
   skins/<id>/bg-dark.jpg   深色外观下的背景图（可以不要）
   ```

`<id>` 就是目录名，只能用小写字母、数字和连字符，它会出现在背景图的网址里。`skin.json` 是这样一份，下面这份可以直接拷去改：

   ```json
   {
     "name": "我的皮肤",
     "icon": ":bolt.fill:",
     "emoji": "🌟",
     "order": 30,
     "mode": "auto",
     "bg": {"light": "bg-light.jpg", "dark": "bg-dark.jpg"},
     "palette": {
       "light": {"--bg": "#ffffff", "--card": "rgba(255, 255, 255, .8)", "--text": "#0f172a", "--muted": "#64748b",
                 "--line": "#e2e8f0", "--hover": "rgba(15, 23, 42, .05)", "--warn": "#d70015"},
       "dark": {"--bg": "#0f172a", "--card": "rgba(30, 41, 59, .8)", "--text": "#e2e8f0", "--muted": "#94a3b8",
                "--line": "#334155", "--hover": "rgba(255, 255, 255, .07)", "--warn": "#ff453a"}
     },
     "chart": {"ZCode": ["#38bdf8", "#0284c7", "#7dd3fc", "#075985", "#0ea5e9", "#bae6fd"],
               "Codex": ["#a78bfa", "#7c3aed", "#c4b5fd", "#5b21b6", "#8b5cf6", "#ddd6fe"],
               "Claude Code": ["#f59e0b", "#b45309", "#fcd34d", "#92400e", "#d97706", "#fde68a"],
               "other": "#94a3b8"}
   }
   ```

- `name`、`emoji`：按钮上显示的就是「emoji 加名字」。`icon` 是菜单栏标题最前面的图标，写 [SF Symbols](https://developer.apple.com/sf-symbols/) 的名字，SwiftBar 按它画。
- `order`：下拉里的顺序，小的在前，没写的排在后面。「跟随系统」总是第一个。
- `mode`：`auto` 是深浅跟着系统，`palette` 里 `light`、`dark` 两套都要有；`dark` 是固定深色，只要 `dark` 那一套。
- `palette`：深浅各一组 CSS 变量，没写的沿用「跟随系统」的值。`--bg` 是页面底色，`--card` 是卡片，`--text`、`--muted` 是主要的字和次要的字，`--line` 是分隔线，`--hover` 是鼠标停上去的底色，`--warn` 是标红。另外几个是带背景图的皮肤才用得上的：`--accent` 和 `--on-accent`（选中的那个标签页和它上面的字）、`--card-line`（卡片四周一圈细线）、`--tip`（悬停提示的底色）、`--veil`（盖在整张背景图上的一层薄薄的底色，最上面一成渐变成不透明的页面底色，右上角的按钮和字才读得清）、`--heading` 和 `--heading-font`（各栏标题的颜色和字体）。`--card` 写不透明的颜色就行：有背景图时卡片多透由下拉里的滑杆定，不用在这里写 `rgba`（写了的话会在滑杆的基础上再透一层）。
- `chart`：图表里三个工具各自的色阶，2 到 12 个 `#rrggbb`。第一个是这个工具自己的颜色，同一个工具下的几个模型按用量从多到少往下取后面的，所以最好深浅交错着排；`other` 是并成「其他」时用的灰。三个工具的名字要和 `/data.json` 里的一样。
- `bg`：深浅各一张，写这个目录里的图片文件名（`.jpg`、`.jpeg`、`.png`、`.webp`），别的目录里的、不是图片的都不认。写了但文件不在，就当没有这张图，皮肤照样能选，只是没有背景。

`skin.json` 读不出来，或者哪一项写得不对（不是合法的 JSON、缺了必填的、颜色不是 `#rrggbb`、`order` 不是整数……），这套皮肤整个不出现，别的皮肤不受影响。背景图是 1920×1140 的 JPEG（浮层的宽高比），整幅清晰的场面图，铺满页面，深色、浅色各调过一版色。换成自己的图也照这个来，覆盖 `bg-*.jpg` 就行。

换了皮肤靠三个接口（`skins.py`）：`GET /skins` 是有哪些皮肤、现在选的是哪套、背景多浓，每次都现读目录；`GET /skins/<id>/<文件名>` 是背景图，只发 `skin.json` 里点了名的那几张，目录里别的文件不给；`POST /skin` 改后两样，请求体是 `{"id": "…"}`、`{"density": 0 到 100 的整数}`，或者两个都有，带别的键的整个不收；页面每分钟取数时都以服务端记的为准。别的网站也能往 `127.0.0.1` 发 POST，所以它除了看来源地址，还要求 `Origin` 一字不差是这个服务自己的地址，不是的一律 403（2026-12-25 用 WKWebView 实测：浮层带的 `Origin` 就是这个地址，下拉展开、选皮肤、拖滑杆都记上了）。

## 菜单栏图标

`menubar.py` 配合 SwiftBar 使用，直接 `import server` 复用采集逻辑。菜单栏常驻今日 tokens，是 ZCode、Codex、Claude Code 三个的合计；配了网关额度时，后面再跟账面余额（见「GLM 网关额度」）。右键菜单里还有盯着的几个模型的可用性，每个模型一行，近 5 分钟和近 60 分钟两个数，低于 75% 标红。最前面的图标跟着图表页选的皮肤走（见「皮肤」）：默认是闪电 ⚡，选了篮球是 🏀，选了第五人格是 🎭，最多 5 分钟跟上。

- **左键点图标**：直接弹出图表页，不用先开菜单再点一行。
- **右键点图标**：出菜单，只放图表里没有的内容——今天最费 token 的会话（只有 ZCode，取会话标题）、代码行数，以及在浏览器里打开图表和刷新的入口；配了网关额度时，还有 GLM 网关的账面余额和已用额度，以及盯着的几个模型的可用性（每个模型一行，近 5 分钟和近 60 分钟两个数，低于 75% 标红，那个窗口里没有请求的写 —）。今日、近 7 天、按天、按模型这些图表里都有了，菜单里不再重复一遍。

左键出图表靠的是 SwiftBar 的两样东西。一是 `webview` 参数：一行里带 `href=` 和 `webview=true`，点了不跳去浏览器，而是由 SwiftBar 在图标下方弹出一张网页浮层，`webvieww`、`webviewh` 设宽高。二是 SwiftBar 2.1.1 的行为（读它的源码 `MenuBarItem.swift` 里的 `barItemClicked` 确认过）：左键点图标时执行的是标题行上的动作，标题行没有动作才打开菜单；右键总是打开菜单。所以 `href` 和 `webview` 要写在第一行，也就是图标自己那一行：

```
:bolt.fill: 454.4M | href=http://127.0.0.1:8787/chart webview=true webvieww=1280 webviewh=792
```

`webvieww`、`webviewh` 是整个浮层的大小。SwiftBar 2.1.1 在网页上面还有一条 32 像素高的标题栏（写着“SwiftBar: 插件名”，见它的 `SwiftBar/UI/WebView.swift`），所以 792 高的浮层里网页是 1280×760。2026-11-28 之前这里写的是 760，网页只有 728 高，页面又是按 760 排死的，结果上下左右都出了滚动条。

浮层显示的就是「图表页」那一节说的页面，所以图表服务必须在运行，点了才有东西。数据读失败时图标显示“读取失败”，左键照样能打开图表页。

浮层关着的时候 SwiftBar 不销毁这个网页，页面的更新靠上一节说的版本号机制。`menubar.py` 不受影响，它每次刷新都重新运行。

**今日数优先用图表服务的缓存，服务不在了就自己算。** 脚本每次刷新先试 `http://127.0.0.1:8787/data.json`——拿到的就是图表页正在显示的那份数，两边严格同一个数，也比自己重算快得多；服务没起（升级重启中、手动停了）就连不上，退回用 `server.collect_usage()` 本地现算，图标照常，只是左键没东西可弹。菜单里的“更新于”跟着取服务端算数的那一刻，本地兜底时才是脚本自己的运行时刻。代码行数走 `server.git_daily(7)`，和签名卡是同一个窗口、同一份缓存。

每 5 分钟刷新一次（文件名里的 `5m`），数字最多比图表页旧 5 分钟。更早是每 20 分钟一次，昨天跑得多的日子，图表页“今日”和图标能差出一倍，看着像对不上；再早是每分钟一次、每次约 1.3 秒：为了算一个今日数去读 30 天的会话文件，每次还把所有仓库的 `git log` 跑一遍。现在今日数优先取服务的缓存，本地兜底也只看最近两天，代码行数半小时才算一次。

图标上的“今日”是三个工具的合计。

用 `bash install.sh` 装，见「安装」。它做的事是：确认装了 SwiftBar（没有的话可以用 Homebrew 装），把下面这个三行的脚本放进 SwiftBar 的插件目录。文件名里的 `5m` 是刷新间隔。

   ```bash
   #!/bin/bash
   DIR="<仓库目录>"
   exec "$DIR/.venv/bin/python" -B "$DIR/menubar.py"
   ```

装好后在 SwiftBar 的设置里勾上 Launch at Login，否则重启后图标不会自己出现。

直接运行 `.venv/bin/python -B menubar.py` 可以预览给 SwiftBar 的内容：第一行是图标，`---` 之后是右键菜单。

## GLM 网关额度

可选。把 GLM 网关控制台首页上的「账面余额」和「已用额度」挪到闪电图标上：标题变成 `⚡ 454.4M · $239.25`，右键菜单多一段「GLM 网关额度」，两行数，点「打开控制台」跳到控制台；图表页合计行的右端也有这两个数，左键点图标就能看到，「今日」一栏里还有今天用掉了多少额度。账面余额低于 $50 时图标和那一行变红，提醒该申请额度了。不配它，图标和以前一模一样。

用起来要两样东西：控制台和登录服务的地址，还有一份登录态。

**地址**写在仓库目录的 `.env` 里（没有这个文件就照 `.env.example` 建一个），每个平台都不一样，所以仓库里不写：

| 键 | 填什么 |
|---|---|
| `GATEWAY_URL` | 控制台首页所在的主机，就是浏览器地址栏里 `/<组名>/dashboard` 前面那一段 |
| `GATEWAY_MANAGEMENT_URL` | 登录服务的主机。换登录态的接口在它上面，不在控制台那台。登录控制台时，开发者工具 Network 里那条 `api/v4/user/login` 请求去的就是它 |

两项都填完整的 `http(s)://` 地址，末尾不带斜杠。

**登录态**要手动从浏览器里交出来一次。数和控制台是同一个接口出来的（`POST /api/v1/usage/quota-summary`），所以两边一样，最多差一次刷新的 5 分钟。这个管理接口只认控制台登录后签发的登录态，推理用的 `sk-` 密钥不行（它只验登录态的签名，不认 `sk-` 密钥，控制台的使用文档也是这么写的）：

1. 浏览器开一个**无痕窗口**，打开控制台首页，用飞书登录。
2. 在那一页的开发者工具 Console（⌥⌘J）里执行，它把登录态复制到剪贴板：
   ```js
   copy(JSON.stringify({accessToken: localStorage.accessToken, refreshToken: localStorage.refreshToken}))
   ```
3. 回终端运行 `.venv/bin/python gateway.py --login`。它读剪贴板，把登录态存进 `.cache/gateway-session.json`（权限 600，`.cache` 不进 git），然后清空剪贴板。
4. 关掉无痕窗口。等下一次刷新（最长 5 分钟），或者在菜单里点「刷新」。

之后不用管。两个令牌的时限（2026-11-29 实测）：`accessToken` 登录后 24 小时过期；`refreshToken` 要到 `accessToken` 过期前半小时才生效，到登录后 30 天过期。所以脚本一天换一次：`accessToken` 快过期时，`gateway.py` 拿 `refreshToken` 向登录服务换一对新的写回文件。没到生效时间它不去换，免得白吃一个“被拒”。`gateway.py --login` 自己不碰网络。

脚本跟着图标每 5 分钟查一次，这次没拿到（断网、超时、接口出错）就显示上一次的数并整段变灰，括号里写原因。

图表页「今日」里的**今日已用**是另一个接口给的：`POST /api/v1/usage/timeseries`，按北京时间的自然日分桶，和控制台「用量」页是同一个数，每次查额度时顺手多问一次。三件事要知道：

- **按请求发生的时间归天。** 昨天深夜的用量不会算到今天，和 token 那一栏「按北京时间归天」是一个口径。
- **按你的账号算，不只是这台 Mac。** 别的设备、别的令牌上用的也在内；token 那一栏只统计这台 Mac，两个数不是一回事。
- **控制台是分批汇总的。** 2026-12-01 实测它和「已用额度」是同一套汇总，每 10 分钟更新一批，比余额实际扣款的时刻最多晚十来分钟。想用余额的变化来算实时的，没有那样做：余额是每笔请求一完成就扣，「已用额度」却是分批跳的，两边对不上，算出来的会比控制台多算或少算一批。

**按模型的金额**和**模型的可用性**也是控制台的内部接口给的，配了登录态就有，不用另外设置：

- **金额**：`POST /api/v1/stats/usage-rollup`，和控制台「用量指标」页「拆分明细 · 按模型」是同一张表。图表页按今天、近 7 天、近 30 天各查一次，写在模型排行和「今天的模型」每行的右端（token 数后面，占比挪到条下面的小字里）；它和「已用额度」是同一套汇总，每 10 分钟更新一批。四件事要知道：
  - **它是网关按你的账号记的，不是「本机 token × 单价」。** 别的设备、别的令牌上用的也在内。
  - **没走网关的模型没有金额。** ZCode 里的 GLM 系列不经过网关，按模型的表里没有它们（网关上偶尔有只有失败请求的同名条目，没有结算请求也没有金额的行不算数，免得在本机的 GLM 用量后面标一个 `$0.00`）；`claude-sonnet-5[1m]` 在网关里也没有同名条目。这些行只显示 token，不显示金额。
  - **本机和网关的 token 数对不完全上。** 2026-12-23 核对同一个 7 天窗口：GPT 系列两边差 10% 以内；Claude 系列请求数接近，本机统计到的 token 却接近网关的两倍（两边口径不同，原因没查）。金额以网关的为准。
  - **按工具看时工具那一行不带金额。** 它的用量里混着没走网关的模型，把下面几个模型的金额加起来不是它完整的金额，不如不写。
- **可用性**：`POST /api/v1/stats/requests`，和控制台「模型实时指标」页是同一个数：近 5 分钟、近 60 分钟两个窗口里，整个用户组所有成员的请求中没失败的占多少。窗口里没有请求的模型接口不返回，显示成 —。它是实时的：图表页开着时每分钟换一次，图标每 5 分钟换一次。

盯哪几个模型由 `.env` 里的 `WATCH_MODELS` 决定，逗号隔开，名字照控制台里的写法；不填就是 `gateway.py` 里 `WATCH` 的那五个。图表页「今日」里那张表一行一个模型，默认盯的五个放得下；填多了「今天的模型」能列的行数会少几行。

两件事要知道：

- **30 天要重新导入一次。** `refreshToken` 登录后 30 天到期。到期后菜单里那一段变成红色的「登录态失效，按 README 重新登录」，照上面四步再来一遍。换令牌时服务端给的新 `refreshToken` 会不会把这 30 天往后延，写这段话时还没到第一次换，没法验证；会的话这条就不成立。
- **换令牌要连得上登录服务。** 登录服务一般是内网地址，和网关不是同一台主机。连不上时 `accessToken` 到期了也换不了，这一段变灰、写着「连不上登录服务」，显示的是上一次的数；回到那个网络里，下一次刷新就换上了，不用重新导入。

要用无痕窗口单独登录，是为了让脚本和自己平时用的浏览器各拿一份登录态：脚本每天换令牌时动的是它自己这一份，浏览器那份不受影响。两处共用一份行不行，没有试过。

登录态在管理接口那里代表你本人的全部权限（能建令牌、申请和审批额度），所以：它只存在本机那个 600 的文件里，只发给 `.env` 里填的这两个主机（控制台查额度、今天的用量、按模型的金额和可用性，登录服务换登录态），不进 git，别拷给别人。`gateway.py` 只会调这几个接口，路径都是它自己写死的。不想要这个功能了，删掉 `.cache/gateway-session.json` 就行。

余额在 `$50` 以下算不足，这个数是 `gateway.py` 里的 `LOW_BALANCE`。组名（地址里的 `default`）是 `GROUP`，换组了要改它，额度是按组算的。

## 运行与维护

运行环境是 macOS，Python 3.9 以上。图表页和菜单栏图标只用标准库；唯一的第三方依赖是飞书 SDK `lark-oapi`，只有签名卡用到。

| 服务 | 入口 | 作用 | 日志 |
|---|---|---|---|
| `com.<用户名>.coding-usage-card.server` | `server.py` | 图表页的页面和数据，只监听 `127.0.0.1:8787` | `logs/server.log` |
| `com.<用户名>.coding-usage-card.feishu` | `feishu_link_preview.py` | 飞书链接预览回调，选装 | `logs/preview.log` |

两个服务都由 launchd 管理，plist 在 `~/Library/LaunchAgents/`，是 `install.sh` 生成的。都设了 `RunAtLoad` 和 `KeepAlive`，登录即启动，进程退出会被自动拉起。

常用命令：

```bash
cd ~/Projects/coding-usage-card
LABEL=com.$(whoami).coding-usage-card   # 服务名的前缀


# 图表服务通不通（访问 / 会 302 转到 /chart）
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8787/chart

# 两个服务在不在运行（前面有 PID 就是在运行）
launchctl list | grep coding-usage-card

# 本地试跑：近 7 天合计
.venv/bin/python -B -c "import server; print(server.get_data()['week'])"

# 本地试跑：飞书回调最后返回的那一行
.venv/bin/python -B -c "import feishu_link_preview as p; print(p.on_url_preview(None).inline.i18n_title['zh_cn'])"

# 本地试跑：控制台的账面余额、已用额度、今日已用，以及盯着的模型的可用性和按模型的金额（要先按「GLM 网关额度」导入登录态；额度拿不到时退出码是 1，可用性和金额拿不到不影响）
.venv/bin/python -B gateway.py

# 单独看 Codex 近 7 天按天的数
.venv/bin/python -B -c "import server; print(server.codex_daily(7))"

# 单独看 Claude Code 近 7 天按天的数（命令行版 + 桌面版）
.venv/bin/python -B -c "import server; print(server.claude_daily(7))"

# 单独看其中一半，近 7 天每次调用一条：命令行版、桌面版
.venv/bin/python -B -c "import server; f, m = server.window_start(7); print(server.claude_cli_items(server.CLAUDE, f, m))"
.venv/bin/python -B -c "import server; f, m = server.window_start(7); print(server.claude_desktop_items(server.CLAUDE_LEDGERS, f, m))"

# 图表页的数据：近 30 天，每天 × 工具 × 四类 token（这里只打印 Codex 那 7 天）
.venv/bin/python -B -c "import server; print(server.collect_usage(7)['usage']['Codex'])"

# 按模型：近 30 天各模型多少 token（M），从多到少
.venv/bin/python -B -c "import server; u = server.usage_daily(); print(sorted(((round(sum(sum(r[1:]) for t in m.values() for r in t.values()) / 1e6, 1), k) for k, m in u['models'].items()), reverse=True))"

# 跑测试：三个来源的读法、按天按模型的汇总、签名卡标题、菜单栏输出、网关额度、网页路由、皮肤
.venv/bin/python -B -m unittest discover -s tests -v

# 看哪些仓库会被统计
.venv/bin/python -B -c "import server; print('\n'.join(server.find_repos()))"

# 改完代码必须重启才生效，两个进程都要
launchctl kickstart -k gui/$(id -u)/$LABEL.server
launchctl kickstart -k gui/$(id -u)/$LABEL.feishu

# 看日志
tail -n 20 logs/preview.log
```

第三条试跑命令会先打一条 LibreSSL 的警告，来自飞书 SDK，不影响结果。`-B` 是为了不往目录里写 `__pycache__`。

换了目录，或者想加上、去掉签名卡，重新运行 `bash install.sh`，它会注销旧的再登记新的。

<details>
<summary>展开一个 plist 示例</summary>

`install.sh` 给图表服务生成的是这样一份，路径和用户名换成你自己的。签名卡那份只有 `Label`、脚本和日志文件不同。

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.you.coding-usage-card.server</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/you/Projects/coding-usage-card/.venv/bin/python</string>
    <string>/Users/you/Projects/coding-usage-card/server.py</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/Users/you/Projects/coding-usage-card/logs/server.log</string>
  <key>StandardErrorPath</key><string>/Users/you/Projects/coding-usage-card/logs/server.log</string>
</dict>
</plist>
```

</details>

## 目录结构

```
coding-usage-card/
├── server.py                # 采集数据 + 图表页的服务（只监听本机）
├── feishu_link_preview.py   # 飞书链接预览回调
├── menubar.py               # 菜单栏图标的数据脚本，配合 SwiftBar 使用
├── gateway.py               # 控制台的账面余额、已用额度和今日已用，给菜单栏图标和图表页用（可选）
├── chart.html               # 图表页，左键点菜单栏图标时显示，看各个模型的用量
├── skins.py                 # 图表页的皮肤：有哪些、选了哪套、背景多浓（记在 .cache/skin.json）
├── skins/                   # 每套皮肤一个目录，skin.json 加背景图，加目录就是加皮肤
│   ├── basketball-jordan/   # 篮球 · 乔丹
│   ├── basketball-kobe/     # 篮球 · 科比
│   ├── basketball-court/    # 篮球 · 球场
│   ├── identityv-poster/    # 第五人格 · 角色
│   └── identityv-manor/     # 第五人格 · 庄园
├── static/
│   └── echarts.min.js       # Apache ECharts 6.1.0，画图用的开源库，不联网取
├── docs/
│   └── chart.png            # 开头那张图表页的截图
├── tests/
│   └── test_usage.py        # 回归测试，用现造的临时数据，不读本机真实的用量
├── install.sh               # 一键安装：建环境、生成插件脚本和 launchd 配置
├── requirements.txt         # 飞书 SDK，只有签名卡用到
├── .env.example             # .env 的样例：两项飞书凭证、控制台和登录服务的地址
├── README.md
├── LICENSE                  # MIT
├── .github/workflows/       # 推送和 PR 时在 macOS 上自动跑测试
├── .env                     # 飞书应用凭证、控制台和登录服务的地址，只放本机，不进 git
├── .gitignore
├── .venv/                   # Python 3.9 虚拟环境
├── logs/
│   ├── server.log
│   └── preview.log          # 长连接日志，以及每次回调的查看者和返回的标题
└── .cache/                  # 代码增删行数的缓存，半小时重算一次；网关的登录态和上一次拿到的额度、按模型的金额、可用性；图表页选了哪套皮肤、背景多浓
```

## 排查

| 现象 | 先看哪里 |
|---|---|
| 卡片上没有预览 | `logs/preview.log` 里有没有 `connected to wss://`。没有就是长连接没连上，查凭证和网络 |
| 卡片上的数字不更新 | 日志里有没有新的 `[回调]` 行。有，说明新标题已经返回给飞书 |
| 打开浮层时右上角写着“更新中…”，数字过一秒多才变 | 正常。先显示的是上一次算好的数，后台重算完会自动更新 |
| 标题变成 `Usage service unavailable` | 括号里是异常类型。跑上面的试跑命令，看完整报错 |
| 图表页的数据拿不到 | `curl -i http://127.0.0.1:8787/data.json`。返回 503 表示采集失败 |
| 图表页是空的，或者左键点闪电图标没弹出图表页 | 先用浏览器开 `http://127.0.0.1:8787/chart`。浏览器也打不开，就是服务的问题，看 `curl -i http://127.0.0.1:8787/data.json`；浏览器能开而图标里不行，是 SwiftBar 这边的问题，跑一下 `.venv/bin/python -B menubar.py`，看第一行里有没有 `webview=true`。服务只监听本机，用别的机器访问连不上是正常的 |
| 左键点闪电图标出来的是菜单，不是图表 | 左键执行标题行的动作是 SwiftBar 2.1.1 的行为，版本更老的话不一定有。升级 SwiftBar，或者用右键菜单里的“在浏览器里打开图表” |
| 改了图表页，点开浮层还是旧的 | 正常会自己重新加载。实在不行只能重启 SwiftBar，有两个坑。一是不要用停用再启用插件来重建图标：SwiftBar 2.1.1 停用插件时不会把图标从菜单栏摘掉，再启用就多出一个闪电图标（2026-11-28 踩过，只能靠重启清掉）。二是不要用 `open -a SwiftBar` 启动它：对已经在运行的它，这等于让它“重新打开”，在 macOS 26 上会弹一个“SwiftBar 已在运行”的说明窗口并抢焦点。稳妥的做法是先 `osascript -e 'quit app "SwiftBar"'`，等它退出，再写一个临时 plist（`ProgramArguments` 指向 `/Applications/SwiftBar.app/Contents/MacOS/SwiftBar`，加 `RunAtLoad`），`launchctl bootstrap gui/$(id -u) <这个 plist>`。这样启动不会弹窗 |
| 近 7 天合计突然少一截 | 可能是 Codex 或 Claude Code 那部分变成了 0。分别跑 `codex_daily(7)` 和 `claude_daily(7)` 看结果 |
| 菜单里没有「GLM 网关额度」，图表页合计行右端也没有 | `.env` 里没填 `GATEWAY_URL`、`GATEWAY_MANAGEMENT_URL`，或者还没导入登录态，见「GLM 网关额度」。配好后最长等 5 分钟，或者在菜单里点「刷新」，再重新打开图表页 |
| 「GLM 网关额度」整段变灰，写着没拿到新的 | 这次请求没成功，括号里是原因。连不上控制台：断网或超时。连不上登录服务：不在公司网络里，`accessToken` 又正好到期了，回到网络里会自己好。接口返回了别的状态码：一直这样就跑 `.venv/bin/python -B gateway.py` 看完整输出。变灰时显示的是上一次的数，下一次刷新会再试 |
| 「GLM 网关额度」变红，写着登录态失效 | 登录后满 30 天了，或者 `refreshToken` 被服务端拒了。照「GLM 网关额度」的四步重新导入 |
| 图标上的余额和控制台首页对不上 | 图标最多旧 5 分钟。跑 `.venv/bin/python -B gateway.py` 现查一次，和首页比 |
| 「今日」里的今日已用和控制台「用量」页对不上 | 控制台每 10 分钟汇总一批，最多晚十来分钟，等一会儿再看。它按北京时间算自然日，按你的账号算（不只是这台 Mac） |
| 图表页「今日」里没有「模型可用性」，排行里也没有金额 | 和额度一样要先按「GLM 网关额度」配好。配好后图表页每分钟会补查一次，图标最长 5 分钟。盯的模型在 `.env` 的 `WATCH_MODELS` 里，名字要和控制台里的一样 |
| 「模型可用性」整张表变灰，写着没拿到新的 | 和「GLM 网关额度」变灰是一回事：这次请求没成功，括号里是原因，显示的是上一次的数和它的时刻，下一次刷新会再试。一直这样就跑 `.venv/bin/python -B gateway.py`，输出里就有可用性和各模型的金额 |
| 排行里有的模型有金额、有的没有 | 正常。金额是网关记的，只有经过网关的模型才有；ZCode 里的 GLM 系列不经过网关，所以没有。见「GLM 网关额度」 |
| 合计行右端有额度，「今日」里却没有今日已用这一行 | 按天用量的接口这次没拿到（控制台升级后接口变了，或者超时），只影响这一行。跑 `.venv/bin/python -B gateway.py` 看「今日已用」那行：写着「拿不到」就一直是接口的问题，余额不受影响 |
| 图表页右上角没有皮肤的按钮 | `skins/` 下没有能用的皮肤（一套都没加，或者 `skin.json` 写坏了），或者图表服务还是没带皮肤的旧版本。跑 `curl -s http://127.0.0.1:8787/skins` 看 `skins` 里有几套，只有一套的话按钮就不出现 |
| 选了皮肤，菜单栏的图标没跟着换 | 图标最多 5 分钟刷新一次；想马上看，在菜单里点「刷新」 |
| 改完代码还是老样子 | 改的如果是 `server.py`，两个进程都要重启 |
| 改名或移动目录后服务起不来 | plist 里写的是绝对路径，不会自己跟着变。改完 plist 要注销再重新登记，见上面的命令 |

## 已知限制

- **只看得到本机。** 在别的电脑上用的 ZCode、Codex 或 Claude Code，不会出现在这里。
- **别处的仓库找不到。** 既不在上面说的四处的 4 层以内，也不是那些工作树所属的仓库（比如直接放在 `~/Documents` 下的仓库），不会被统计。
- **依赖 Codex 的内部格式。** `token_usage_record` 如果在升级后改了名字，Codex 这部分会悄悄变成 0，不会报错。
- **同样依赖 Claude Code 的内部格式。** 命令行版的 `message.usage` 字段、桌面版清单的字段名和 `surface` 的取值，升级后如果变了，Claude Code 这部分会悄悄变小或变成 0，不会报错。Claude 桌面版 2026-10-06 起，Pro 和 Max 套餐的新 Cowork 任务跑在云端，不落本地文件，本来就统计不到。留在本地的 Cowork 会话有清单也不算，这里只认 `surface` 是 `code` 的。
- **服务只听本机，没有鉴权。** 端口 8787 只绑定 `127.0.0.1`，别的机器连不上。以后要是改回对外监听，得先加上鉴权。
- **模型按记录里的名字原样显示。** 只有大小写不同的会并成一个；同一个模型的不同写法（比如 Claude Code 的 `claude-sonnet-5[1m]` 和 `claude-sonnet-5-5`）算两个。没有模型名的记在 `(未知)` 下，用量为 0 的不显示。
- **浮层大小是写死的。** `menubar.py` 的 `CHART` 里设的是 1280×792，其中网页占 1280×760，没有按屏幕大小自适应。
- **网关额度依赖控制台的内部接口。** 查额度的接口、换登录态的接口和它所在的主机、金额单位（十亿分之一美元）、令牌的时限，都是从控制台页面的前端代码和实际请求里摸出来的（2026-11-29），没有正式的接口文档背书。控制台升级后要是变了，这一段会变灰、写着原因（金额认不出来时不会显示错数）；图标上的其他数字不经过它，不受影响。今日已用走的也是内部接口（`timeseries`，2026-12-01 摸出来的），它拿不到时只是「今日」里那一行不显示，余额和已用额度不受影响。按模型的金额（`stats/usage-rollup`）和可用性（`stats/requests`，都是 2026-12-23 摸出来的）也是内部接口：拿不到时金额不显示、可用性那张表显示上一次的数并变灰，余额和图标上的其他数字不受影响。
- **有几样不该提交到 git。** `.env` 是应用密钥和控制台的内网地址；`logs/` 里有查看者的 open_id 和长连接地址参数；`.venv/` 是整个虚拟环境；`.cache/gateway-session.json` 是控制台的登录态，在管理接口那里代表本人的一切权限。

## 参与

发现问题、想加功能，或者读了某个工具的记录格式有变化，都在 GitHub 上开 issue 或提 PR。

- 改完代码跑一下测试：`python3 -B -m unittest discover -s tests -v`。测试用的是现造的临时数据，不需要本机有真实的用量，也不需要飞书 SDK。
- 每个 PR 和每次推送到 `main`，都会在 macOS 上用 Python 3.9、3.12、3.13 自动跑一遍测试。
- 三个工具的记录格式是从各自的本地文件里摸索出来的，升级后可能变。变了的话对应那一部分会悄悄变成 0，发现了请开 issue。

许可证是 MIT，见 `LICENSE`。`static/echarts.min.js` 是 Apache ECharts，按 Apache-2.0 使用，没有改动过。

## 演进

| 日期 | 做了什么 |
|---|---|
| 2026-11-11 | 第一版 `server.py`：本机面板页面，带 `og:title` 等元信息，按文件头注释，当时的思路是让飞书抓页面时读到实时数字。数据是 ZCode 用量库和 git 提交两路。同晚打包了静态说明页 |
| 2026-11-12 | 改为主动回调：新增 `feishu_link_preview.py`，用长连接接收链接预览事件并直接返回标题。两个进程交给 launchd 常驻，当天 10:32 首次连上 |
| 2026-11-25 | token 满 1000M 时显示为 B |
| 2026-11-26 | 近 7 天合计并入 Codex 用量；签名标题改成全英文的一个合并数字 |
| 2026-11-26 | 目录改名为 `coding-usage-card`，plist 和本文里的路径跟着改，服务名保持原样 |
| 2026-11-26 | git 统计范围从只看 `~/Projects` 扩大到四处，工作树归到主仓库，同一仓库只算一次 |
| 2026-11-26 | 新增菜单栏图标 `menubar.py`，配合 SwiftBar 常驻今日 tokens，点开看明细 |
| 2026-11-27 | 近 7 天合计并入 Claude Code 用量，命令行版和桌面版的 Code 模式都算；抽出 `window_start()` 等公共函数，Codex 的读法不变 |
| 2026-11-27 | 新增图表页 `chart.html`：每天乘以工具的柱状图、token 构成和明细表，用 Apache ECharts 画。三个工具的用量拆成四类 token，由 `usage_daily()` 采近 30 天，图表页和菜单栏图标共用。菜单栏图标里加一行“用量图表”把它弹出 |
| 2026-11-27 | 用量按模型拆开：每条用量带上模型名，`usage_daily()` 多出 `models`。图表页改成以模型为主——每天乘以模型的柱状图、模型排行，去掉和它重复的数字卡、构成图和明细表。菜单栏图标改成左键直接弹出图表页，右键菜单只留图表里没有的内容。测试放进仓库 `tests/test_usage.py` |
| 2026-11-28 | 图表页加“今日”一栏：合计、调用次数、和前几天日均的对比、按工具和四类 token 的比例条、今天的模型。页面改成铺满浮层、不出滚动条。`/data.json` 带页面版本号，页面发现版本变了自动重新加载 |
| 2026-11-28 | 去掉网页面板，`/` 转到图表页，服务改成只监听 `127.0.0.1`。图标脚本只算它要用的数：今日数只取最近两天，代码行数缓存半小时；插件改名为 `ai-usage.20m.sh`，每 20 分钟刷新。图表页去掉页面标题 |
| 2026-11-28 | 图表页打开提速：浮层每次打开都会重新加载页面（SwiftBar 的行为），实测 0.8 秒花在等服务器重算上。改成数据接口先把上一次的结果给出去、后台重算，服务启动时预热；画图库延迟加载并走浏览器缓存，静态文件支持 304。内容出现的时间从约 0.9 秒降到约 0.09 秒 |
| 2026-11-28 | 签名卡的算法和图表页统一：`collect()` 不再单独写一套只有 ZCode 的按天查询，三个工具都走同一套按天采集再相加；代码行数抽成 `week_code()`，签名卡和图标共用 |
| 2026-11-28 | 新增 `install.sh`：建环境、生成 SwiftBar 插件脚本和 launchd 配置，签名卡可选；服务名改成按用户名生成。README 去掉作者机器上的路径和内网域名，加英文简介 |
| 2026-11-29 | 菜单栏图标的今日数改成优先取图表服务的缓存（`/data.json`），和页面严格同一个数；服务没起再退回本地现算，菜单里的“更新于”也跟着取数据真实的计算时刻。插件改名 `ai-usage.5m.sh`，刷新间隔 20 分钟 → 5 分钟——之前数字最多旧 20 分钟，跑得多的日子和图表页差得像口径不一致 |
| 2026-11-29 | 闪电图标加上 GLM 网关的账面余额和已用额度（可选）：新增 `gateway.py`，拿控制台的登录态去查 `quota-summary`，accessToken（24 小时）过期前自动向登录服务换新的，拿不到时用上一次的数。控制台和登录服务的地址放 `.env`，登录态从浏览器拷进 `.cache/`，都不进 git；不配就不显示，图标和以前一样 |
| 2026-11-29 | 图表页的合计行右端显示 GLM 网关的已用额度和账面余额：图表服务读的是 `gateway.py` 的缓存（菜单栏图标每 5 分钟查一次额度时写的），两边不用各查各的；页面打开时缓存超过 2 分钟就在后台补查一次，最多一分钟查一次，断网时不会跟着页面的请求一次次去试 |
| 2026-12-01 | 图表页「今日」一栏加上 GLM 网关的今日已用额度：`gateway.py` 每次查额度时多问一次控制台的按天用量接口（`timeseries`，按北京时间的自然日），和「用量」页是同一个数；拿不到时只是这一行不显示，余额和已用额度不受影响。没有用余额相减来算：实测余额是每笔请求一完成就扣，「已用额度」却分批跳，两边对不上 |
| 2026-12-24 | 图表页加上 GLM 网关按模型的金额（模型排行、「今天的模型」每行的调用次数后面，走网关的模型才有）和盯着的几个模型的实时可用性（合计行下面一条，近 5 分钟 / 近 60 分钟，低于 75% 标红；右键菜单里也有一段）。`gateway.py` 多查两个控制台接口，金额 10 分钟、可用性 30 秒各管各的有效期；盯哪几个模型由 `.env` 的 `WATCH_MODELS` 定 |
| 2026-12-24 | 图表页精简：去掉「今日」里的两条比例条（按工具、按四类 token）和各处的调用次数，合计行只留 token 合计；「模型可用性」从合计行下面的一条改成「今日」里的一张表，一行一个模型；近 7 天时柱子底下标周几，近 30 天不标 |
| 2026-12-25 | 图表页可以一键换皮肤：右上角的下拉里选「跟随系统」、篮球三套（乔丹、科比、球场）或第五人格两套（角色、庄园），换配色、背景图和图表里三个工具的色阶，菜单栏标题的图标跟着换；下拉里还有一根调背景浓淡的滑杆。每套皮肤是 `skins/` 下的一个目录（`skin.json` 加背景图），加目录就是加皮肤；选了哪套、背景拖到多浓记在 `.cache/skin.json`，页面用 `POST /skin` 改它，只认本服务自己的页面发来的请求 |
