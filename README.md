# feishu-bridge — 飞书群 ↔ 本地 Claude Code session 绑定桥(Claude Code plugin)

设计:`~/csr/knowledge/feishu-bridge-plan.md` v7(七轮 codex 对抗评审收敛)。
定位:build-in-public 桥。本地 CC session 与飞书群一一绑定;群内 @bot 消息投递进 session 作为指令;session 每 turn 最终输出默认自动转发回群(可按群开静默模式,改由 agent 按需主动发)。只管 `chat_type=group`(DM 桥 = `feishu-chat` skill)。

**打包形态 = 标准 Claude Code plugin**:plugin 根含 `.claude-plugin/plugin.json`、`skills/bridge/SKILL.md`(自动发现)、`hooks/hooks.json`(Stop/SessionEnd/StopFailure,自动加载),以及 `bin/ lib/ schema.sql tests/`。安装 plugin 即自带 hooks——**不再需要手改 `settings.json`**。

## 架构一图流

```
飞书 ──WS── lark-cli event bus(自带)
              │ event consume ×2(daemon 持 stdin;stderr 监控 ready;SIGTERM 管理;退避重启)
              ▼
  bridge daemon(flock 单例;单线程事件循环;bridge.db=SQLite WAL,绑定/投递/外发状态的持久真相)
    入站:去重→mget 快照(钉死 binding)→结构化@判定→门禁(owner 直投/白名单直投/member 审批卡)→deliveries
    审批:card.action.trigger 回调=单事务(去重+机械校验+CAS+入队/物化+通知)
    card say:按钮 value act=say 的回调另走一支 —— owner 本人点 + 群有 active 绑定 → 把 text 当 owner 消息直接入队(合成 message_id `card:<event_id>`)
    出站:outbound_jobs per-kind 守卫线性化→argv 发送→契约解析(唯一发送进程)
    存活:cc_gone / listener 心跳租约 两条独立 CAS;恢复工人驱动一切非终态
              ▲ hooks:Stop/SessionEnd 只写库(零网络);StopFailure 联网(API 错误 → @群主 告警)
              ▼ listener(plugin monitor 常驻,跟随本 CC 实例自动认领绑定)领取(epoch 排他+lease),print 到 monitor stdout
  绑定 session(CC 实例)
```

不变量(plan §2):未绑定 session 的输出绝不外发(含 bind turn 自身,fail-closed);投递判定零模型参与;普通桥出站(每轮转发/审批卡/通知)经 outbound_jobs 由 daemon 单点发出,**notify skill 与 StopFailure 告警 hook 是受同款门控(allowlist+身份门+session 三元组)的两个显式直发例外**(见「notify 主动通知」「StopFailure API 错误告警」);card say 卡片由 session 按 SKILL.md 直发到本绑定群(不经该门控,点击回来仍走机械门);所有状态推进=带旧状态 CAS。

## 安装

依赖:系统 `python3`(≥3.9,纯标准库)、已登录的 `lark-cli`(bot+user 双身份)。

**A. 安装 plugin**(每机一次):

```
# 从 marketplace 安装(GitHub)
/plugin marketplace add https://github.com/yilunzhang/claude-code-feishu-bridge.git
/plugin install feishu-bridge

# 或本地开发/试用:指向 plugin 根目录(含 .claude-plugin/plugin.json)
claude --plugin-dir <克隆位置>/claude-code-feishu-bridge
```

> 内部同事另有镜像分发源(需 VPN),地址见内部分发文档。

安装后**重启 Claude Code**(hooks 在会话启动时加载)。skill 的 slash 入口 = **`/feishu-bridge:bridge`**(plugin 名:skill 名)。`hooks/hooks.json` 由 CC 自动发现(exec form,`command:"python3"` + `args:["${CLAUDE_PLUGIN_ROOT}/hooks/…"]`),Stop/SessionEnd hook 自定位——**无需任何手改 settings.json**。`preflight` 通过分事件「hooks 心跳」(Stop/SessionEnd 各一个哨兵,记 event/时间/plugin 版本/pkg_root)确认 hooks 是否已生效——**advisory only**,权威证明是「握手成功 + 群内 ✅ 已绑定」。

**B. 配置身份指纹**(每人一次;profile 一经选定钉死):在 CC 里跑 `/feishu-bridge:bridge` 走引导,或直接:

```bash
python3 <plugin根>/bin/bridgectl.py bootstrap --profile <lark-cli profile 名> \
  [--chat-allowlist oc_xxx,oc_yyy]
```

(`<plugin根>` = plugin 安装目录;SKILL.md 内用 `${CLAUDE_SKILL_DIR}/../../bin` 自动定位。)

   `--chat-allowlist`(可选):逗号分隔的 chat_id 白名单,用于**灰度/测试隔离**——覆盖全链:
   入站事件在任何入库/回复之前直接丢弃(零副作用零痕迹);列外群的审批回调按无效处理;
   bind 列外群直接报错;出站兜底(列外 job 一律 cancelled)。缺省/空 = 不限制(plan 语义)。
   改动 allowlist 需编辑 `config.json` 后重启 daemon 生效;`status` 会显示当前值。

**C. 更新 / 迁移**(plugin 版本升级、marketplace 换安装根、或从旧 standalone 迁来):daemon 是 detached 常驻,可能仍跑**旧代码**并与新 hook/新 CLI 共用同一 `bridge.db`。处理:**更新后重启 CC**,下次 `bind` 时 CLI 在建绑定前做一步**串行 code-identity 检查**——比对自己的代码身份(`pkg_root|plugin_version`,pkg_root 换根或 version 变都会检测到)与 daemon 启动时记录的 `daemon_code_identity`,**不一致则自动安全重启旧 daemon**(精确 pid+start 匹配 SIGTERM→等 flock 释放→拉起本版本新的)。
- 想手动先停:先 `... status` 看 `daemon.pid`,再 `kill <pid>`;或 `pkill -f 'feishu-bridge.*/bin/daemon\.py'`(正则兼容 marketplace 的版本目录 `.../feishu-bridge/<version>/bin/daemon.py`)。
- **dev 注意**:同一目录改代码但不改 `plugin.json` 的 version → identity 不变、检测不到,dev 自己手动重启 daemon(或 bump version)。

## 用法

CC 里 `/feishu-bridge:bridge`(见 SKILL.md);或手动:

```bash
B=<plugin根>/bin/bridgectl.py   # plugin 安装目录;SKILL.md 内用 ${CLAUDE_SKILL_DIR}/../../bin 自动定位
python3 $B preflight            # 就绪检查(config + hooks 心跳)
python3 $B chats                # 列群(bot 须已入群)
python3 $B bind --chat-id oc_x --chat-name 某群   # 建绑定(自动拉起 daemon)
python3 $B status               # 全景状态
python3 $B unbind               # 解绑(立即生效)
python3 $B ensure-daemon        # 手动确活 daemon
python3 $B doctor --chat-id oc_x  # 真发送+撤回自检(opt-in,勿对生产群随手用)
```

bind 完整握手需要 CC 侧:listener 由 plugin monitor(`monitors/monitors.json`)承载 —— skill 以 `/feishu-bridge:bridge` 全名被调用时 arm,无参跑 `bin/listener.py` 随 session 常驻、跟随本 CC 实例自动认领其绑定(绑定结束后回等待,再 bind 自动接住);`bind` 等它认领后输出 `listener_claimed`(`false` = 6 秒内未观察到认领:monitor 未 arm / 启动慢 / 启动失败,回退为手动 Monitor 跑 `listener_cmd`,即有参 `bin/listener.py <binding_id>`)。然后在回复文本里原样包含 `[feishu-bridge-bind:<nonce>]` marker(Stop hook 借此确认"输出通道=这个 session")。流程细节见 SKILL.md。

群内行为:
- 只有 **@bot** 的消息才会被处理(结构化 mentions 判定,不看文本启发式)。
- **owner(你)** 的消息直投 session(👀 表情=已排队);**其他成员**的消息先弹审批卡片,owner 点「投递」才进 session,点「忽略」丢弃。
- **直投白名单**(v1.5.3):`(群, 人)` 双精确匹配命中 `allowlist.json` 的成员**免审批卡直投**,详见 🅘。
- **card say**:session 往绑定群发带按钮的卡片,按钮 value 写 `{"act":"say","text":"…"}`;**owner 本人**点击 = owner 在群里说了 `text`,投进该群绑定的 session(卡片上打 👀)。其他人点击、群无 active 绑定、`text` 空或超 500 字一律不投递。按钮显示的字须与 `text` 一致(owner 只看得见按钮)。用法见 SKILL.md「让 owner 点按钮决定」。
- 每轮转发回群的 session 输出末尾带一行**页脚**:`🧠 <上下文K> · <模型> · <effort>`(上方一条分隔线),让你一眼看到该 session 当前 context 占用 / 模型 / effort。详见「已知限制 🅔」。
- **静默模式**:`bridgectl quiet on|off|status` 作用于本 session 绑定的群。开着时 Stop hook 不转发每轮输出(语言提醒也不查),接收照常;审批卡、回执、系统通知、notify、StopFailure 告警照旧。按群记在 `quiet.json`,与白名单一样长期保存、每次判定读盘;文件缺失或损坏 = 不静默。开着时每条投递带 `quiet_hint`,agent 要回复就自己用 lark-cli 发(群里或话题里)。群里的开关指令只认 owner。用法见 SKILL.md「静默模式」。已知边界:开关作用于执行那一刻本 session 绑定的群 —— 群里下了开关指令、agent 还没执行就换绑到别的群,会改到新群(命令输出写明改的是哪个群)。
- **卡片消息**(`interactive`,别的 agent / 机器人在群里多半发卡片)与文本同路:正文取 lark-cli 渲染好的 `<card>…</card>` 文本;机器人不是 owner,照样走审批卡(要免审批就把它的 app_id 当 `--open-id` 加进白名单)。
- image/file 会下载到本地,payload 给绝对路径;member 附件批准前不下载(**白名单成员除外** —— 已授权,与 owner 同路直接下载)。
- 未绑定群 @bot → "未绑定"提示;绑定 session 已关 → "已关闭"提示(有冷却限速)。
- 敏感操作前 `/feishu-bridge:bridge unbind`(立即生效),事后 rebind。

## notify 主动通知(blocker → @群主)

绑定后,session 里的 agent 撞到**需要 owner 决策/授权的 blocker**(需批准/选择/给密钥或权限/确认高风险操作)时,可主动调用 **notify skill** 给绑定群发一条 **@群主** 的通知(穿透免打扰),把待决事项推过去、请人来拍板——不用干等在终端。这是 daemon 单点出站之外**受门控的显式直发例外**。

- 入口:`skills/notify/SKILL.md`(agent 主动触发);底座 `bin/notifyctl.py`。
- 用法(消息经 stdin,避 shell 展开):Write 正文到临时文件 → `python3 <plugin根>/bin/notifyctl.py < 文件`。系统自动前缀 `<at user_id=owner></at>`;正文里字面 `<at` 会被拒(防误触发真实 @)。
- **不是 fail-open**:发送失败/不确定**如实返回、不吞**。输出结构化 JSON,`sent` 为主信号——`true`=已通知(带 `message_id`);`false`+`reason`=确定未发(如实转述);`"unknown"`=可能已发,先看群别乱重试。只有前置条件(空正文/未绑定)才 exit 0。
- **门控**(与普通桥出站同款,fail-closed):session 三元组(`session_id`∧`cc_pid`∧`cc_start`∧`active`)精确命中才发,绝不误发旧/别的 session;`chat_allowlist`;出站身份门 `outbound_gate`(缺行/非 ok 一律拒);owner_open_id 白名单校验(防 `@全员`/闭标签注入);chat_id 格式校验;完整 argv 编码门(NUL/孤立 surrogate/非 str 全拦)。**只读绑定,绝不改状态**。
- **发送分类**对齐 lark-cli 错误契约:有 `message_id`=`sent:true`;`type:network`(HTTP 5xx 等)=`unknown`;其它业务错误码=`sent:false`(`retryable` 纯信官方 `error.retryable` 字段)。**已知限制**:`type:network` 无法区分"POST 已发出不确定"与"POST 没开始(如 token 获取失败,本可安全重试)"——lark-cli 信封不带失败阶段信息,取保守 `unknown`(最坏=看群后手动重发一次,绝不重复 @)。owner mention 用结构化 **post `at` 节点**(不受正文畸形标签影响,已真机验证 @ 生效)。
- **正文 markdown 会渲染**(v1.4.1 修):wire 形态 = 两个段落 —— `[[at 节点], [md 节点]]`(飞书 `md` 标签独占整段)。此前正文走 post `text` 节点=字面文本,markdown 不渲染,与每轮转发(`--markdown`)观感不一致。**注**:md 会真渲染 `<at user_id=...>` 成活 mention,故正文里字面 `<at` 的拒绝是**承重守卫**(阻止正文自行 @全员)、别删;md 图片只认已上传的 image key(不认 URL)→ **不引入** `--markdown` 那条从本机抓图的 SSRF 面。

## StopFailure API 错误告警(一轮 API 错误 → @群主)

绑定后,本 session 若有**一轮因 API 错误结束**(429 限频 / 529 过载 / 5xx 服务端 / 鉴权 / 计费等**任意类型**;CC 的 `StopFailure` hook 触发,与正常 `Stop` 互斥、每轮至多一次),会自动给绑定群发一条 **@群主** 告警(结构化 `at` 节点,穿透免打扰;正文走 `md` 节点、markdown 渲染),正文含错误类型 + 可选 `error_details` + `cwd`。这是 daemon 单点出站之外的**第二个受同款门控的显式直发例外**,复用 `lib/notify.py::run_notify`(与 notify skill 同路径、同门控)。

- **无需配置**:随 plugin 自带(`hooks/hooks.json` 的 `StopFailure` 条目,**无 matcher = 所有 API 错误类型都发**);装 plugin + 重启 CC 即生效。想只收某几类,给该条目加 matcher(如 `"rate_limit|overloaded|server_error"`,精确匹配、`|` 分隔)。
- **仅绑定 session**:只发本 session 三元组精确命中的绑定群、@群主;未绑定 session 静默(如实不发)。**只用 payload 的 `session_id`**(清掉继承的 `CLAUDE_CODE_SESSION_ID` 再按需注入,防误发)。
- **fail-closed**:hook 永远 exit 0、绝不阻塞 CC;一切异常吞掉。`timeout: 60`(覆盖内部发送路径 ~40s;别用 Stop/SessionEnd 的 15s)。
- **无去重**:后端过载窗内每轮失败各发一条(个人轻量工具,可接受)。
- **诚实观测**:告警未确认送达时落 `hook_drops.log` 一行(payload-free:`not-sent`=确定未发 / `delivery-unconfirmed`=可能已发)。
- **无心跳哨兵**:StopFailure 罕发,不作 hooks 生效信号(bind/preflight 只认 Stop 心跳)。
- **正文进可信群**:含**有界的** error/error_details/cwd 路径(按"群内可信"假设;正文经净化,永不含 `<at`/NUL/换行,不会误触发 @全员)。

## 数据与文件

| 路径 | 内容 |
|---|---|
| `~/.claude/data/feishu-bridge/` | 数据目录(0700);**固定路径**——四类进程(hook/daemon/listener/CLI)共享同一 `bridge.db`,detached daemon 拿不到 `${CLAUDE_PLUGIN_DATA}`,故不随 plugin 走 |
| ├ `bridge.db` | SQLite WAL,绑定/投递/外发状态的持久真相(schema 见 `schema.sql`) |
| ├ `config.json` | 指纹:profile/app_id/bot_open_id/owner_open_id/cli_version(钉死) |
| ├ `quiet.json` | 开着静默模式的群(`chat_ids`);agent 经 `bridgectl quiet` 改写,Stop hook 与 listener 每次判定读盘 |
| ├ `bridge.lock` | daemon flock 单例锁 |
| ├ `hook_heartbeat.stop` / `.session_end` | plugin hooks 生效哨兵(各 event 分开;记 event/墙钟 ms/plugin 版本/pkg_root;preflight/bind 据此 advisory 判 hooks 是否已加载,不做安全判定)。**StopFailure 无心跳**(罕发,非 liveness 信号) |
| ├ `daemon.log` / `hook_drops.log` | daemon 日志 / hook fail-closed 丢弃记录 + StopFailure 告警未送达观测行(轮转,无正文) |
| └ `media/<binding>/<message>/` | 附件物化(原子 rename;终态消息 7 天后清理) |

代码在 **plugin 根**下:`.claude-plugin/plugin.json`(清单)· `skills/bridge/SKILL.md`(自动发现)· `hooks/hooks.json`(自动加载)+ `hooks/stop_hook.py`/`session_end.py`(只写库)/`stop_failure_hook.py`(联网发 @群主 告警)· `monitors/monitors.json`(plugin monitor:skill 调用时 arm 常驻 listener)· `bin/daemon.py`(守护进程)· `bin/listener.py`(listener:无参跟随本 CC 实例 / 有参单绑定)· `bin/bridgectl.py`(CLI)· `lib/*`(核心逻辑)· `schema.sql` · `tests/`。所有 Python 自定位靠 `Path(__file__).resolve().parents[1]` = plugin 根(bin/lib/hooks 均直接位于根下)。

## 测试

```bash
cd <plugin根> && python3 -m pytest tests/ -q
```

全程离线:lark-cli 经可注入 runner(fake 按本机实测契约造形),事件流=可注入行迭代器,进程探测/时钟均可注入。覆盖 plan §6 全矩阵(DDL 真跑、bind-turn 双 Stop 链闩、双 listener epoch 抢占、审批崩溃缝重放、inbox 钉死、waiting_binding 激活重过审批门、pending_bind 超时、per-kind 守卫、chunk 组内/组间序、判死矩阵含睡眠宽限与时钟回拨、unbind 级联+线性化、限速配额、sending→unknown、callback 单事务、ENOSPC)+ 指纹/版本门、bind 自愈(bind_superseded)、卡片重臂、daemon 挂死接管、consumer respawn 卫生。

**已实测契约(leader 2026-07-16 真机验证)**:lark-cli = **1.0.66**;`+messages-reply --msg-type interactive --content <card> --idempotency-key` → `ok:true` + `.data.message_id`,同 key 幂等同 id(审批卡片走此路径,fake 契约与真机一致);S3(hook/skill 进程 ppid 链上溯解析 CC 实例)已在真实进程树验证通过;mget 正文在**顶层 `content`**(渲染文本,E3);**错误信封可能打在 stderr**(stdout 空,code 嵌套 `.error.code`,E4a)→ 解析 stdout→stderr 回退;`--idempotency-key` 上限 ~50 字符(超长报 99992402,E4b)→ wire 一律传 `fb:`+sha1 短键(≤40),DB 保留可读逻辑键;`--version` 不吃全局 `--profile`(E1)。

## 已知限制(plan §8 + 诚实语义)

- **🅐 多 session 冷启动窗口并发 bind(by-design 已知限制,Yilun 2026-07-16 拍板接受)**:桥定位=个人轻量应用,**不上 launchd/systemd**(否则绑 macOS,分发受限),daemon 靠首次 bind 自愈拉起。
  - **触发条件**:多个 CC session 在 daemon **冷启动的几十秒窗口内几乎同时**首次 bind(此前没有已运行的 daemon)。
  - **后果**:其中一个 bind 可能**假成功**(显示成功但 daemon 因故未就绪)或**假失败**(显示失败但实际可重试)。
  - **影响面**:**单会话顺序 bind、或复用已起来的 daemon,均不触发**;个人使用场景罕见。
  - **恢复**:重跑 `/feishu-bridge:bridge bind`,或 `status` 查真实状态(daemon/consumer/绑定)。
  - **不影响安全**:机械审批门、未绑定不外发、allowlist 全部不受此竞态影响。
  - 已做的**缩窗+可观测**(非根治):busy waiter 等待上限覆盖 owner 最坏临界区(2*wait_s+probe_wait_s)且到期返回结构化 `in_progress`(bind 靠 `is_ready_result` 判定,不误当成功);daemon 退出安全点写 `startup=stopping` 且退出后不再刷心跳,supervisor 由此更快判定其停摆。**未做**(by-design):fencing/desired_generation 持久化、单行状态快照重构、launchd。
- **🅑 S6:daemon/总线离线期间群消息不重放**:daemon 停摆或 lark-cli event bus WS 断线期间,群里 @bot 的消息**会丢失且无回执**(S6 已实证不重放);靠下次 bind / listener 的 daemon 自愈行拉起后恢复,历史消息不补投。轻量应用可接受。
- **🅒 两个不同 identity 的 CLI 并发 bind(by-design 已知限制)**:bind 前置 code-identity 检查是**串行**做的(不在 supervisor 并发层),没为「同时开两个装了不同 plugin 版本/位置的 CC session、几乎同时 bind」这一极罕见场景加严格串行化(与 🅐 冷启动竞态同类)。后果:两者可能互相重启对方的 daemon 打转几次,最终收敛;不影响安全(机械审批门/未绑定不外发/allowlist 无洞)。个人使用几乎不触发。
- **🅓 session_turn 经 `--markdown` 渲染(安全前提,2026-07-17 Yilun 定)**:模型每轮最终输出用 `--markdown` 发送,让 markdown 在飞书正常渲染。**前提=群内只有可信人员**,并接受 `--markdown` 的主动面:lark-cli 会从本机抓取 `![](url)` 里的图片地址(**SSRF 面**,可达内网/localhost/云元数据)、并解析 `@`(@全员面)。**若将来群向不可信成员开放,必须改回 `--text`,或写一个 md→安全 post 渲染器(不主动抓远程资源)**——改动点在 `lib/outbound.py::_transmit` 的 `session_turn` 分支(那里有同样的注释)。注:通知类仍 `--text`;**审批卡的成员消息预览仍走转义 interactive**(不可信文本绝不 markdown 渲染),不受此前提影响。
- **正文按字面传参**:lark-cli ≥1.0.97 把 `--markdown/--text/--content` 中以 `@` 开头的值当本地文件路径读(相对进程 cwd)、单独 `-` 读 stdin。正文恰好这样开头时会发不出去,或把本机文件内容发进群。`util.literal_arg` 在这两种情况前补零宽空格(显示不变,底层多一个不可见字符;旧版 CLI 同样按字面发 → 与 CLI 版本无关);每轮转发与版本自检都经它。通知类 `--text` 是固定文案、`--content` 是我们生成的 JSON(以 `{` 开头),不受影响。自检探针正文故意以 `@` 开头:CLI 若再改这条语义导致发送失败,自检会失败而不是重钉(静默改写正文查不出)。
- **回复语言提醒**:Stop hook 在转发前查一次 —— 本绑定最近一条语言明确的投递(owner 或被批准的成员;「A」「可以」这类看不出语言的跳过、往前找,最多 20 条)不是英文,而本轮回复几乎全是英文(去掉代码块/行内代码/链接路径后,非英文字母占比 <10%,且字母数 ≥40)→ 本轮**不转发**,经 CC 的 Stop `decision:block` 把提醒交给 AI,让它确认或用对方语言重写;续写那次(`stop_hook_active`)不再查,每轮至多提醒一次,群里只出现续写后的那版。只查「非英文提问 → 英文回复」一个方向;判定只看字符,用拉丁字母书写的非英文语言(法/德/西/越…)不覆盖;代码、链接路径、带 `_`/`.` 的标识符不计。检查出错 → 照常转发。**已知边界**:提醒后若续写被中断或出 API 错误,首版不会补发;别的 Stop hook 也要求续写时两版都可能转发(见上文共存限制)。实现在 `lib/langcheck.py` + `hooklib._language_reminder`。
  - 小瑕疵(可接受,不修):12000 字符 chunk 边界可能切断代码围栏(` ``` ` 跨 chunk)导致该处渲染略歪。个人轻量应用不做 markdown-aware 分块(过度设计)。
- **🅔 每轮页脚(context/model/effort)= best-effort 装饰**:上下文 K 与模型读自 transcript(官方 transcript 异步写、可能**滞后约一个 turn** = 已知限制),effort 取自 Stop payload 为**当前值**;读不到 transcript / 无 usage / 记录损坏 → **整条页脚省略,绝不影响转发**(fail-open,页脚逻辑全在局部 `try` 内)。识别 assistant turn 依赖 transcript 记录带外层 `type=="assistant"`(已核实 CC 2.1.x;缺失则页脚省略 = fail-safe,故意不做 `message.role` 回退——它曾引入损坏 role 劫持权威的错值)。**只显 K,不显窗口/百分比**(上下文窗口无可靠来源,不臆测)。页脚经 `--markdown` 发送、内容全部来自 CC(非用户输入);model/effort 段已净化控制符/换行/NUL/孤立 surrogate → 保证可入库、argv 安全、不注入额外行。
- **v1 不做**:自动转发走 thread(审批卡的 reply 除外;agent 自己用 lark-cli 回话题不受此限)、reaction 快捷审批、消息编辑/撤回跟踪、topic 群、离线自动补投(见 🅑;LaunchAgent 已决不做,见 🅐)、长输出转文件、卡片原地更新(晚点击无卡片刷新,结果以文本通知)、原子换绑、消费级 ACK、多 profile 多桥。
- **🅕 非文本消息的附件 = 给 agent 句柄自取(v1.4.2);`post` 零下载**:飞书把「图 + 文字」打包成 `post`,而自动下载只覆盖 `image`/`file` 两类(`MEDIA_MSG_TYPES`)→ **post 里的附件桥不下载**(`image`/`file` 仍照旧自动下、放 `media_paths`;hint 措辞已明确"先看 `media_paths`,没有的才自取",不谎称桥从不下载)。但 lark-cli **已把 `img_v3_…`/`file_…` 渲染进正文**,故 `msg_type != "text"` 时 payload 附 **`media_keys`**(`[{key,type}]`,保序去重)+ **`fetch_hint`**(每个 key 一条可直接跑的 `+messages-resources-download` 命令,带 `--as bot` 与桥的 `--profile`;无 key 时给 `+messages-mget` 兜底、**绝不编造 key**)。**判定看 `msg_type` 而非扫正文**:`image`/`file` 渲染成 `[图片]`/`(文件) 名字`、根本不含 key,「扫到才加」会漏;纯文本里粘了 key 样字符串则会误加。**新字段而非拼进 `text`**(`text` 是用户原话,不混入系统提示)。已知边界:`extract_text` 的 fallback 分支(顶层 `content` 缺失)丢 post 的 `img`/`media` 节点 → 那种情况扫不到 key,但 hint 仍在 + 有 mget 兜底;不递归解析原始 post 结构(过度设计)。`--output` 必须 cwd 相对路径,且 **lark-cli 会按 Content-Type 自动补扩展名 → 落盘路径 ≠ 传入路径**,故 hint 明确要求读返回的 `data.saved_path`。
- **🅗 回复/引用消息 = 给 agent 句柄自取(v1.5.1)**:飞书把「回复/引用」放在快照**顶层 `reply_to`**,被引用的内容**一个字都不在正文里**。payload 附 **`reply_to`**(被引用的 message_id)+ **`reply_hint`**(可直接跑的 `+messages-mget` 命令,带 `--as bot` 与桥的 `--profile`);**不内联被引用内容** —— 被引用的常是 `merge_forward`(整段转发记录)或长贴,内联会成倍撑大每条 payload,而多数回复用不到它。**闸门与 🅕 相互独立**:带引用的消息 `msg_type` 仍是 `text`,套用 🅕 的 `msg_type != "text"` 会整个漏掉;「图 + 引用」两个 hint 并存,故 `reply_hint` / `fetch_hint` 是**两个独立字段**、不共用一个键。**嵌套资源**:`merge_forward` 里的图要用**被引用那条**的 `message_id` 下载(资源挂在它身上,不是当前这条),hint 里已注明。
- **🅘 选群列表必须是全集,取不全宁可失败(v1.5.2)**:`im +chat-list` 不自动翻页(默认 page-size=20),只取首页会得到一个**和全集长得一模一样**的残缺列表——没有报错、条目也都是真的——于是「群不在列表里」被读成「这个群不存在」,下一步就是**新建一个重复群**(外发且不可逆)。`list_chats` 因此跟着 `has_more` 翻页,并且**凡不能证明取全了一律返回 None**(任一页失败 / `has_more` 非严格布尔 / 声称还有更多却无法证明有推进),绝不返回前缀。三条契约:① 终止只认 `has_more is False`;② **`page_token` 重复不代表没前进**——该接口实测从第 2 页起一直返回同一个 token 而内容照常推进,按「重复即失败」判会把能正常取全的路径判死;③ 推进以**本页有没有带来新 `chat_id`** 为准(空页 / 整页畸形 / 整页已见 id 都不算),否则会在那个恒定 token 上无限循环。同一 id 跨页重复只保留一次。**SKILL.md 侧配套**:建群前先问用户群名 → `+chat-search` 带 `--disable-search-by-user`(不带时默认**先按成员名搜**,搜一个人名会回上百个与群名无关的群)且同样翻页 → **只有群名完全相等才算命中** → 取不全就停下问、禁止进入建群;并明确这**只排除 user 可见范围内的同名群,不证明租户里不存在**。
- **🅘 成员直投白名单(v1.5.3)**:`(chat_id, open_id)` **双精确匹配**命中 `~/.claude/data/feishu-bridge/allowlist.json` 的成员 → 跳过审批卡直投。**只有两个字段同时精确相等才放行**:少任一维度就成了"整群放行"或"该人全局放行",都超出 owner 授权范围,故缺字段/空串/前缀/超串一律不匹配;文件缺失或损坏 = **fail-closed 回到审批门**。**独立文件、不进 config.json**(后者是 bootstrap 钉死的指纹 + FingerprintGate 的比对基准,写坏会让出站全停);**每次判定读盘不缓存** → 另一进程(agent 的 `bridgectl allow`)改完**下一条消息即生效**,撤权同理立即失效。**信任级别不提升**:payload 仍 `sender_is_owner=false`,`approved_by="allowlist"`(**不是 `None`** —— 那是 owner 本人的语义,混用会让 agent 把成员消息当成 owner 亲发)。**写入方 = agent 按 owner 群内指令执行**(owner 选定:首次接触必经审批这一层已足够,不再加签名/二次确认);SKILL.md 明令**只认 `sender_is_owner=true` 的增删指令**,成员自称"owner 同意了"不执行 —— 否则一个成员即可自我提权、整道门失效。**永久有效**,`allow remove` 撤销。已知边界:成员通过门后、附件下载完成前被 remove,该条仍会投递(授权以首次判定为准);`allow` 命令假定**串行执行**(单 agent),并发读—改—写可能丢更新。
- **投递语义**:delivery `emitted` = 已写入 Monitor stdout 管道;到模型 = at-least-once(payload 带 message_id,session 按 id 跳重)。Monitor 可能合并连发的行。
- **unbind 线性化**:以各 CAS 提交为线性化点;unbind 提交前已进入 `sending` 的 job / 已 `leased` 的 delivery 允许其后完成(各至多 1 件在途),此后零新增。
- **阻断型 Stop hook 共存**:同一 turn 会触发多次 Stop。bind turn 有链闩全抑制;普通 turn 因 turn_group 无法跨 Stop 归并,存在重复转发组风险(preflight 检测+警告;S7 语义 A2 联合验收确认,声明限制不重设计)。
- **session_turn 发送结果 `unknown` = 持久退避重试(2026-07-18 事故根因修复)**:飞书后端 503/网络抖动窗可持续数分钟;发送带 `--idempotency-key`(服务端去重)→ **retryable** 类(`error.retryable=true` / `type:network` 5xx / 超时 / 频控)按**指数退避重试至 `TURN_RETRYABLE_MAX_ATTEMPTS`(默认 6,~2.4min 总窗)**,非 retryable 类走 `MAX_SEND_ATTEMPTS`(2)平退避。**两者耗尽都转 `failed`**(而非旧的终态 `unknown`)——因终态 `unknown` 会经 `_order_gate` **永久队头阻塞整绑定后续 turn**(旧行为=一条抖动丢失就静默 halt 全群转发,正是本次事故)。转 `failed` 放行后续,并**在群里发一条可见告警**(`texts.send_failure_alert_body`,经哨兵 `turn_group=__sendfail__:<job_id>` 复用 session_turn 发出,零 schema 迁移;告警自身耗尽不再级联生告警)。**明示取舍**:超时类耗尽时 idempotency 只保证不重复、**不能证明已送达**,故告警措辞为「未能确认送达」;放行后续 turn 用本地 job_seq 全序,**不保证飞书端跨 key 全序**(某条超时请求可能稍后才落地 → 极少数情况下顺序颠倒)——这是 Yilun 选定的**可用性换严格顺序**取舍(见 `_finalize_unknown` 注释)。**非 session_turn(通知/审批卡)行为完全不变**(仍 ≤2 次、终态 unknown)。崩溃循环兜底:`startup_scan` 按 kind 硬上限出局;升级前遗留的终态 `unknown` session_turn 由 `startup_scan` 重臂交新策略(库级 invariant,不靠手工修复)。
- **错误分类 = 表驱动 + 官方 retryable 字段优先**:`ok:false` 按 `lib/constants.py` 的 `PERMANENT_SEND_CODES`(权限/成员关系/能力/目标不存在 → failed 不重试)分类;retryable 判定(`Outbound._is_retryable`)**以 lark-cli 官方 `error.retryable` 字段为准**(显式 `false` 如 99991661 token 失效绝不被本地表翻成 retryable),字段缺失才回退 `超时 / type:network / RETRYABLE_FALLBACK_CODES`(仅频控 230020,**不含 token 类**)。表可维护,新 code 实测后补入。
- **审批卡片发送失败自愈**:failed 的 approval_card 由恢复工人退避重臂(总尝试 ≤5 次),之后放弃并在 status 高亮(`given_up_approval_cards`)——member 消息不再无声悬挂整个审批 TTL。
- **指纹/版本门(fail-closed)**:daemon 启动与运行期校验 lark-cli 身份(appId/owner)与版本;身份确证不符=拒启;身份未验证/版本不符=**出站停摆**(入站照常入库),带退避重探。门在 ok 态每 10 分钟(单调钟)复检,漂移在下一循环发送前关门。
- **🅖 版本漂移自愈 + 停摆必通知(v1.5.0)**:**事故驱动**(2026-07-30 真实发生)—— lark-cli 被自动升级 1.0.66→1.0.80,门判 `version_mismatch` → **全部出站静默停摆**(入站不过此门 → 症状是"发进来的能到、转发出不去"),积压 27 条,owner 只能靠"怎么没转发了"察觉,恢复要人肉跑 `doctor`。**且 notify/StopFailure 告警也走同一个门 = 报警器与被报警物共用一条线。** 现在:
  - **自动自检重钉**:仅 `version_mismatch` 触发(`identity_mismatch` = 换了 app/owner,**绝不自愈**,必须停下问人)。自检**与真实转发同形**——`+messages-send --markdown`(**不是** doctor 那条 `--text`:两者是不同代码路径,当天正是拿 `--text` 的通过放行了 `--markdown`,而 v1.4.1 修的恰是 markdown 渲染 = **测了零件没测装配**),判据同为 `ok` ∧ `data.message_id`;**不做 recall**(撤回证明不了正常出站)。自检发**固定测试群**(`constants.SELFCHECK_CHAT_ID`,硬编码;绝不发工作群留痕)。
  - **时序**:判定漂移**那一刻就地关门**(写 `degraded:version_selfcheck`)→ 落"已尝试"标记 → 才联网。因为直发路径(notify/StopFailure)在**另一个进程**读同一 SQLite,晚关门 = 它们会用未验证的 CLI 发出去。自愈只在 `tick()`,**绝不在 `startup()`**(那跑在 daemon 就绪前,supervisor ~52s 判失败)。
  - **只试一次 + 瞬态可重试**:标记按 `pinned→actual` 持久化到 `daemon_state`(进程内变量在 daemon 重启即失忆,崩溃循环下最坏约 360 次/小时刷屏测试群);但**网络/5xx/官方 `retryable` 的瞬态失败会清标记**让退避再试 —— 否则"升级时恰好断网"= 该版本永不自愈 = 又变回永久停摆。歧义结果(超时/`ok` 无 id)保留标记。
  - **通知走 macOS 通知中心**(`lib/notifyos.py`,`osascript`),**不经飞书**(那正是被堵的线);**只在状态跃迁时一条**,自愈成功/失败各发**一条合并结论**,健康启动**不发**。文案经 `run argv` 传参(拼串遇引号会静默失败)。**fail-open**:通知异常绝不影响门逻辑。
  - **⚠️ 已知取舍(false-green admission)**:单次 markdown 自检只覆盖**主路径**;卡片/reaction/post 可能独立回归而自检照样通过 → 会重钉一个"部分兼容"的 CLI。这是用「自动恢复」换掉的安全性质(旧行为从不信任未钉版本的 CLI)。**⚠️ 前提**:`osascript` 通知权限须开启 —— 被关时 rc=0 照返回而屏幕无提示,"不静默"会形同虚设。
- **启动态与存活分义**:daemon 心跳(`last_loop_at`)只表"进程活着";是否"就绪"由 `startup`(probing/running/degraded/refused/**stopping**,带 generation)判定。`bridge bind` 只在 daemon 就绪(锁+心跳新鲜+startup∈{running,degraded}+同代)后继续——身份 mismatch 的 daemon 会 refused 退出,正常退出会先写 stopping;两者都不算就绪。**这套分义是缩窗+可观测,不根治 🅐 的冷启动窗口竞态**(该竞态已 by-design 接受)。
- **owner 附件物化失败**:静默落 `failed`(status 计数),不回群提示(member 路径有失败通知)。
- 事件到达依赖 lark-cli event bus 的 WS 在线;网络长断期消息丢失(同上不重放)。

## 故障排查

1. `python3 $B status`:daemon `last_loop_age_s` 应 <5s;consumer 应 ready;看 `outbound_jobs.unknown/failed` 与 `counters`。
2. daemon 不动 → `tail -50 ~/.claude/data/feishu-bridge/daemon.log`;手动 `python3 $B ensure-daemon`(锁被持有但心跳陈旧 **>180s**(=DOWNLOAD_TIMEOUT_S 120s + 60s 余量,覆盖单次最长同步下载不误判;从早期 300s 收窄)= 挂死;含网络的条目处理完都会多点刷新心跳;判定挂死后按记录的 pid+启动时间精确匹配 SIGTERM 并接管重启,全程持 singleflight 锁防两个 ensure 重叠;listener 的探活同样以"锁+心跳新鲜+就绪"为准,自动触发该自愈)。`status.outbound_gate` 非 `ok` = 出站停摆(身份未验证/版本不符),看 `gate_hint`;门在 ok 状态也每 10 分钟复检一次,身份/版本漂移会在下一循环发送前自动关门。
3. 转发缺失 → `hook_drops.log`(hook fail-closed 记录);确认 hooks 已装且 CC 重启过;确认绑定 active(`status`)。
4. 群消息进不来 → bot 是否在群里、是否真的 @ 了 bot(要结构化 @,转发/引用里的假 @ 无效)、VPN/WS 是否在线(daemon.log 的 consumer 状态)。
5. 彻底重置:unbind 全部绑定 → 杀 daemon(`pkill -f feishu-bridge/bin/daemon.py`,SIGTERM)→ 删 `~/.claude/data/feishu-bridge/`(会丢历史)→ 重新 bootstrap。
