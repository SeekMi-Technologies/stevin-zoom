# Stevin Zoom integration 方案

## 1. 目标和边界

- bot 进 Zoom 会议，记录带发言人的 transcript 和聊天框消息。
- 会后由 Stevin harness 出总结和按人的 todo，发到团队群。
- 会中说「Stevin，…」或在聊天框 @ 它，它在聊天框回答。
- **不动 core、webui、hl-edge**。全部用现成的 automation（custom webhook）、custom MCP 和 skill。
- 先在 stevinbeta 验证，再开到 acme 日常用。只进公司 Zoom 账号下的会，不分发。

## 2. 四个环节

| 环节 | 做法 |
|---|---|
| 记录 | ElevenLabs `scribe_v3_live`。Zoom 按人给单独音频，每人一条转写连接，文字自带名字；一段在哪结束由转写服务判断（Zoom 不通知「停了」） |
| 触发 | 一次发言结束后这段文字里有 bot 名字，或聊天框里 @ 它 |
| 干活 | 把 transcript 带满到上限 POST 给 automation，harness 自己判断该做什么 |
| 回复 | harness 用 MCP 的 `send_chat` 回聊天框；会后总结发 Slack |

没有单独的「判断模型」。这和 Claude Meetings 文档描述的方式一致（必须说名字才触发）。已知的不足：
「Stevin 帮我弄一个…我想想」之后不带名字的后半句不会触发，要再叫一次名字。真实使用中经常遇到再加判断模型。

### 发言怎么切

- 名字来自 Zoom：每个人的音频是单独一路，各自一条转写连接。
- 边界来自转写服务：实测 Zoom 只通知「谁在说话」，不通知「停了」，静音时也持续送底噪。所以每人的音频持续送给 ElevenLabs，由它判断这个人说完了一段（`turn_prediction`）。
- sidecar 自己不做停顿检测，不断句，没有写死的等待。
- 转写是流式的，说话过程中就有文字，所以实时 transcript 是现成的。

### transcript 归谁

- 转写模型生成，sidecar 存在自己的磁盘上，不经过 Stevin。
- Stevin 只在 automation 运行时读它，只写总结和 todo，不复述原文。
- 原文通过 sidecar 的链接给大家看：进会时发在聊天框（实时），会后放在总结消息里。

## 3. 组成

| 东西 | 在哪 |
|---|---|
| sidecar | 本 repo，每个 org 一个容器 |
| `meeting-notes` skill | `skills/meeting-notes/SKILL.md`，装到 org |
| automation：会后总结、会中请求 | org 的 automation 页面，custom webhook 触发 |
| hl-ops | 加 sidecar 容器和公网入口（配置，不是代码） |

## 4. sidecar

### 写死的行为

- 进会后在聊天框发「Stevin 正在记录本次会议」加实时 transcript 链接。
- 整场转写，聊天框消息按时间插进 transcript。
- 离会后一定发一次 `meeting_ended`，带 `X-Idempotency-Key`，失败重试。
- 同一时间只进一场会。

### 事件

| event | 什么时候 | payload |
|---|---|---|
| `meeting_ended` | bot 离会 | 主题、起止时间、参会人、transcript、transcript 链接 |
| `mention` | 一次发言或一条聊天消息里叫了 bot | 谁、原话、到此为止的 transcript（放不下时保留最近的部分） |

automation 把事件放进 prompt 的上限是 64,000 字符。放不下时带 `transcript_truncated: true`，
harness 用 `read_transcript` 读其余部分。

### MCP（公网 https，token 鉴权，按 custom MCP 安装）

| 工具 | 功能 |
|---|---|
| `join` | 按会议链接进会并开始记录 |
| `leave` | 离会，随后触发 `meeting_ended` |
| `status` | 是否在会中、哪场会、参会人 |
| `send_chat` | 往当前会议的聊天框发消息 |
| `read_chat` | 读当前会议的聊天记录 |
| `read_transcript` | 分段读某场会的 transcript |
| `list_meetings` | 列出最近记录过的会议 |

登记 automation 地址只走配置文件，见 `config.example.toml`。

## 5. 写死和可定制

| | 内容 | 在哪改 |
|---|---|---|
| 写死 | 进会、告知、转写、transcript、会后一定触发一次 | sidecar 代码 |
| 可定制 | 总结格式、语言、todo 怎么写 | `meeting-notes` skill |
| 可定制 | 发到哪个群、用什么模型、允许用哪些工具 | automation |
| 开关 | bot 名字、转写关键词、事件发给哪些 automation | sidecar 配置文件 |

## 6. 阶段

| 阶段 | 内容 | 验证方式 |
|---|---|---|
| 1 会后总结 | 进会、按人转写、transcript、`meeting_ended`、默认 skill | 一条命令让 bot 进会，开 10 分钟会，结束后群里收到总结和按人的 todo |
| 2 MCP 和链接 | 七个工具、公网入口、transcript 链接 | 在 Slack 里 @Stevin 发 Zoom 链接，它自己进会；让它往聊天框发一句话 |
| 3 会中互动 | `mention` 事件 | 会中口头或在聊天框叫它查一个 Linear issue，它在聊天框回答 |
| 4 上 acme | 在 acme 上装 MCP、skill、建 automation | 同样三项在 acme 上过一遍 |
| 5 可选 | 语音模式（`gpt-live-1`） | 打开开关后它能出声 |

## 7. 接入 UX

**管理员，一次性**
1. hl-ops 里给 org 加 sidecar 容器，填 Zoom 和 ElevenLabs 凭证。
2. 在 MCPs 页面装 custom MCP：填 sidecar 的 URL 和 token。
3. 装 `meeting-notes` skill。
4. 建 automation「会后总结」：trigger 选 custom webhook；goal 写「按 `meeting-notes` skill 处理这场会议，发到 #某群」。
5. 建 automation「会中请求」：trigger 选 custom webhook；goal 写「回答会议里的请求，用 `send_chat` 回复」。
6. 把两个 automation 的地址和 key 填进 sidecar 配置，重启。

**团队成员，日常**
1. 在 Slack 里 `@Stevin` 加会议链接：「记录一下这个会」。
2. 会里出现 Stevin，聊天框里出现「正在记录」和 transcript 链接。
3. 会中说「Stevin，…」或在聊天框 @ 它，它在聊天框回答。
4. 会议结束，群里收到总结、按人的 todo 和 transcript 链接。

## 8. 限制和还没确认的

- 同一时间一场会（Zoom SDK 一个进程一场会）。
- Zoom 的 Meeting SDK 官方声明不支持 bot 或 AI notetaker，所以只内部用。
- automation 以创建者的身份运行：会里任何人让它建 issue，创建人都是 automation 的创建者。
- 没确认：某人不说话时 Zoom 是否仍然发他的音频；审批确认卡出现在哪；transcript 链接保留多久（建议 30 天）；hl-ops 公网入口的配法。
