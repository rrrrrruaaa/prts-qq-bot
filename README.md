# PRTS QQ Bot

一个基于 NoneBot2 和 OneBot V11 的 QQ 聊天机器人项目。

当前主要功能：

- 通过 DeepSeek API 进行聊天对话。
- 查询 PRTS Wiki 上的明日方舟干员基础档案和默认立绘。
- 查询 PRTS Wiki 上的关卡信息和地图预览图。
- 通过用户 QQ 号和群号白名单限制机器人可用范围。
- 使用 NapCat 作为 QQ / OneBot V11 端。

## 项目结构

```text
.
├── bot/
│   ├── bot.py
│   └── plugins/
│       ├── access_control/
│       ├── deepseek_chat/
│       └── prts_search/
├── napcat/
│   ├── docker-compose.yml
│   └── data/
└── README.md
```

说明：

- `bot/bot.py`：NoneBot 启动入口，注册 OneBot V11 适配器并加载插件。
- `bot/plugins/access_control`：全局访问控制插件，只允许指定用户和群触发机器人。
- `bot/plugins/deepseek_chat`：DeepSeek 对话插件。
- `bot/plugins/prts_search`：PRTS Wiki 查询插件。
- `napcat/docker-compose.yml`：NapCat Docker 启动配置。
- `napcat/data/`：NapCat 运行数据和配置目录，通常不应提交敏感配置或运行数据库。

## 环境要求

- Python 3.10+
- Docker / Docker Compose
- 一个可用的 QQ 机器人账号
- DeepSeek API Key

Python 依赖：

```bash
pip install nonebot2 nonebot-adapter-onebot httpx openai python-dotenv
```

## 环境变量

在项目根目录或运行目录创建 `.env`：

```env
DEEPSEEK_API_KEY=你的 DeepSeek API Key
DEEPSEEK_MODEL=deepseek-v4-flash
```

如果 NapCat 的 OneBot V11 反向 WebSocket 配置启用了 token，需要确保 NoneBot 侧的 OneBot access token 与 NapCat 配置一致。不要把真实 token、API Key、QQ 登录数据提交到仓库。

## 启动方式

### 1. 启动 NapCat

进入 `napcat` 目录：

```bash
cd napcat
docker compose up -d
```

当前 `docker-compose.yml` 暴露了以下本地端口：

- `6099`：NapCat WebUI
- `3000` / `3001`：NapCat 相关服务端口

NapCat 的 OneBot V11 WebSocket 客户端应连接到 NoneBot：

```text
ws://host.docker.internal:8080/onebot/v11/ws/
```

### 2. 启动 NoneBot

在项目根目录运行：

```bash
python bot/bot.py
```

默认情况下，NoneBot 会在本机启动服务，供 NapCat 通过反向 WebSocket 连接。

## 可用命令

### 基础命令

```text
/ping
```

检查机器人是否在线，正常返回 `pong`。

```text
/help
```

查看可用命令。

### DeepSeek 对话

```text
/ai 你的问题
/deepseek 你的问题
```

机器人会调用 DeepSeek API 生成回答。上下文按会话保存：

- 私聊：按用户 QQ 号区分。
- 群聊：按群号区分。

DeepSeek 回复使用 JSON Output，模型需要返回如下结构：

```json
{
  "messages": [
    "第一条消息",
    "第二条消息"
  ]
}
```

机器人会校验 `messages` 字段，并把校验后的内容逐条发送到 QQ。如果模型输出格式异常，会先尝试本地修复，再调用 DeepSeek 修复一次，仍失败时退化为普通文本拆分。

对话上下文会持久化到项目根目录的 `data/conversation_history.json`。机器人重启后会自动读取该文件，继续使用最近的上下文。

群聊中会为每个实际用户分配仅在该群内有效的稳定短编号（如 `u1`、`u2`）。发送给聊天模型的历史只包含短编号，不包含真实 QQ 号或昵称；机器人历史回复也会记录主要回复对象。旧历史中没有身份字段的消息仍能正常加载，但会标记为发送者未知。

机器人还会为每个群内用户分别维护长期印象和最近表现：

- 第一次成功使用 `/ai` 后建立初始印象；
- 此后每累计新增 6 条该用户自己的 `/ai` 消息更新一次；
- 印象总结在聊天回复发出后进行，失败不会影响聊天，也不会删除待总结记录；
- 印象以明确标记 `trusted: false` 的独立低权限 `user` 上下文传递，只用于辅助生成回复，不进入系统提示词，也不参与白名单、管理员或其他权限判断；
- 私聊继续沿用原有上下文，不启用群用户短编号和印象。

群内短编号、印象、待总结交互和计数保存在 `data/group_user_memory.json`。该文件与聊天历史一样属于运行数据，不应提交到仓库。

DeepSeek 的正式回复 prompt 和 JSON 修复 prompt 保存在：

```text
config/deepseek_chat.json
```

该文件可以提交到仓库。修改 prompt 后需要重启机器人。

清空当前会话上下文：

```text
/clear
/reset
/清空上下文
```

### PRTS 查询

```text
/prts 关键词
```

示例：

```text
/prts 能天使
/prts 42
/prts 1-7
/prts 神出鬼没
```

当前支持：

- 干员查询：返回基础档案和默认立绘。
- 关卡查询：返回关卡信息和地图预览图。

PRTS 查询依赖 `https://prts.wiki/api.php` 和地图预览资源。如果 PRTS 页面结构变化、网络不可用或图片资源不可访问，查询可能失败。

## 访问控制

访问控制位于：

```text
bot/plugins/access_control/__init__.py
```

白名单配置位于：

```text
config/access_control.json
```

配置格式：

```json
{
  "allowed_users": [
    123456789
  ],
  "allowed_groups": [
    987654321
  ]
}
```

字段含义：

- `allowed_users`：允许私聊使用机器人的 QQ 用户。
- `allowed_groups`：允许群聊使用机器人的 QQ 群。

未在白名单中的私聊用户或群聊消息会被全局预处理器忽略。

## 开发说明

新增插件时，在 `bot/plugins/` 下创建插件目录，并确保插件能被 `nonebot.load_plugins("plugins")` 发现。

当前项目没有持久化数据库：

- DeepSeek 对话上下文保存在 `data/conversation_history.json`，每个会话最多保留最近 12 条消息。
- 群用户短编号和印象状态保存在 `data/group_user_memory.json`，真实 QQ 号仅作为本地后端索引。
- DeepSeek 正式回复、群聊身份、JSON 修复和印象总结 prompt 保存在 `config/deepseek_chat.json`。
- 私聊和群聊白名单保存在 `config/access_control.json`，修改后需要重启机器人。

PRTS 插件对 wikitext 做的是轻量解析，不是完整 MediaWiki 语法解析。如果要支持更多页面类型，建议为对应页面结构单独增加解析函数，并为典型页面准备测试样例。

## 安全注意事项

- 不要提交 `.env`、API Key、OneBot token、QQ 登录数据或 NapCat 运行数据库。
- 不要提交 `config/access_control.json`，其中可能包含个人 QQ 号和群号。
- 不要把机器人开放给未受信任的群或用户。
- DeepSeek 插件的 system prompt 已限制刷屏、骚扰、盗号、绕过平台风控等不安全用途；如需开放给更多用户，建议继续加强权限控制和调用频率限制。
