# Bot Message Recall

KiraAI 的 QQ Bot 消息撤回插件。管理员可以在 QQ 中回复 bot 自己发送的某条消息，然后使用命令撤回它；也可以让 LLM 在管理员触发的会话中调用工具完成撤回。

当前版本只支持 QQ / NapCat，不修改 KiraAI 核心代码，不新增第三方依赖。

## 功能特性

- 支持管理员回复 bot 消息后快捷撤回。
- 支持 LLM 工具 `recall_bot_message`。
- 默认只允许撤回当前 bot 自己发送的消息。
- 默认校验目标消息属于当前会话，降低误撤风险。
- 支持审计日志，便于排查谁在什么会话中发起了撤回。
- 聊天命令撤回成功时保持静默，失败时才回复错误原因。

## 安装

将插件目录放到 KiraAI 的用户插件目录：

```text
KiraAI/
  data/
    plugins/
      bot_message_recall/
        main.py
        manifest.json
        schema.json
        README.md
```

启动或重载 KiraAI 后，在 WebUI 的插件配置中填写管理员 QQ。

## 配置项

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `admin_users` | `[]` | 管理员 QQ 号列表，一行一个。为空时所有撤回入口都会拒绝执行。 |
| `tool_enabled` | `true` | 是否向 LLM 暴露 `recall_bot_message` 工具。关闭后聊天命令仍可使用。 |
| `verify_bot_sender` | `true` | 撤回前校验目标消息是否由当前 bot 发送。强烈建议保持开启。 |
| `strict_session_check` | `true` | 撤回前校验目标消息是否属于当前会话。建议保持开启。 |
| `audit_log_enabled` | `true` | 是否记录审计日志。 |

审计日志位置：

```text
data/plugin_data/bot_message_recall/audit.jsonl
```

## 聊天命令

管理员在 QQ 中回复 bot 的某条消息，然后发送以下任一命令：

```text
/撤回
/recall
/rc
```

可以在命令后补充原因：

```text
/撤回 内容发错
/rc 重复回复
```

行为说明：

- 撤回成功：不额外回复确认消息。
- 撤回失败：回复失败原因。
- 命令会被插件拦截，不会继续进入 LLM 上下文。

## LLM 工具

插件会注册工具：

```text
recall_bot_message
```

参数：

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `message_id` | 否 | 要撤回的 bot 消息 ID。为空时会尝试使用当前用户消息中的回复目标。 |
| `reason` | 否 | 撤回原因，会写入审计日志。 |

工具安全限制：

- 只有当前触发用户在 `admin_users` 中时才会执行。
- 默认只允许撤回当前 bot 自己发送的消息。
- 默认只允许撤回当前会话内的消息。
- `tool_enabled=false` 时，LLM 不会看到该工具。


## 常见问题

### 为什么撤回成功后没有回复？

这是刻意设计。撤回成功后如果再发一条确认消息，聊天窗口会多出新的 bot 消息，反而影响观感。失败时插件仍会回复原因。

### 为什么必须配置管理员 QQ？

撤回属于高权限操作。`admin_users` 为空时插件会拒绝所有撤回请求，避免安装后默认开放敏感能力。

### 支持 Telegram、Discord 或微信吗？

当前不支持。第一版只调用 QQ / NapCat 的 `get_msg` 和 `delete_msg` 能力。后续如果要支持其他平台，建议先在适配器层抽象统一的撤回接口。

## 限制说明

- 平台可能限制撤回时间窗口，超出平台允许范围时会失败。
- bot 需要具备撤回目标消息的权限。
- 私聊场景下，如果 NapCat 未返回完整对端字段，插件会尽量校验私聊类型，但无法像群聊一样严格比对群号。
