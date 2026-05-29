from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Optional

from core.chat.message_elements import Reply, Text
from core.chat.message_utils import KiraMessageBatchEvent, KiraMessageEvent, MessageChain
from core.plugin import BasePlugin, Priority, logger, on, register_tool
from core.provider import LLMRequest
from core.utils.path_utils import get_data_path


COMMANDS = {"/撤回", "/recall", "/rc"}
TOOL_NAME = "recall_bot_message"


def _normalize_list(value: Any) -> list[str]:
    """兼容 WebUI 列表、逗号分隔文本和单值配置，避免管理员配置被意外忽略。"""
    if value is None:
        return []
    raw_items = value if isinstance(value, list) else [value]
    result: list[str] = []
    for item in raw_items:
        text = str(item).replace("，", ",").replace("\n", ",")
        result.extend(part.strip() for part in text.split(",") if part.strip())
    return result


def _as_bool(value: Any, default: bool) -> bool:
    """WebUI 通常传布尔值；这里额外兼容手写 JSON 中的字符串布尔值。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "enable", "enabled", "是", "启用"}:
        return True
    if text in {"0", "false", "no", "off", "disable", "disabled", "否", "关闭"}:
        return False
    return default


class BotMessageRecallPlugin(BasePlugin):
    """QQ bot 消息撤回插件。"""

    def __init__(self, ctx, cfg: dict):
        super().__init__(ctx, cfg)
        self.admin_users = _normalize_list(cfg.get("admin_users", []))
        self.tool_enabled = _as_bool(cfg.get("tool_enabled"), True)
        self.verify_bot_sender = _as_bool(cfg.get("verify_bot_sender"), True)
        self.strict_session_check = _as_bool(cfg.get("strict_session_check"), True)
        self.audit_log_enabled = _as_bool(cfg.get("audit_log_enabled"), True)
        self.data_dir: Path = get_data_path() / "plugin_data" / "bot_message_recall"
        self.audit_path: Path = self.data_dir / "audit.jsonl"

    async def initialize(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if not self.admin_users:
            logger.warning("[BotRecall] admin_users 为空，撤回功能会拒绝所有请求")
        logger.info("[BotRecall] 插件已启用，当前仅支持 QQ/NapCat")

    async def terminate(self):
        logger.info("[BotRecall] 插件已终止")

    @on.llm_request(priority=Priority.HIGH)
    async def hide_tool_when_disabled(self, _event: KiraMessageBatchEvent, req: LLMRequest, *_):
        """关闭工具开关时，从本次 LLM 请求中移除工具定义，避免模型误用。"""
        if self.tool_enabled:
            return
        if req.tools:
            req.tools = [
                tool for tool in req.tools
                if tool.get("function", {}).get("name") != TOOL_NAME
            ]
        if req.tool_funcs and TOOL_NAME in req.tool_funcs:
            req.tool_funcs = dict(req.tool_funcs)
            req.tool_funcs.pop(TOOL_NAME, None)
        if not req.tools:
            req.tool_choice = "none"

    @on.im_message(priority=Priority.HIGH)
    async def handle_recall_command(self, event: KiraMessageEvent):
        """拦截管理员快捷命令，避免撤回指令继续进入 LLM 上下文。"""
        if event.is_stopped or not event.message.chain:
            return

        text = self._extract_text(event).strip()
        command, reason = self._parse_command(text)
        if not command:
            return

        try:
            result = await self._recall_from_event(
                event=event,
                message_id=None,
                source="command",
                reason=reason or "管理员聊天命令",
            )
            if not result.startswith("撤回成功："):
                await self._send_command_result(event, result)
        finally:
            event.discard(force=True)
            event.stop()

    @register_tool(
        name=TOOL_NAME,
        description=(
            "撤回当前 QQ 会话中 bot 自己发送的一条消息。"
            "只有当前触发用户在插件 admin_users 白名单内时才会执行。"
            "优先传入明确的 message_id；如果用户当前消息是回复 bot 消息，也可以不传 message_id。"
        ),
        params={
            "type": "object",
            "properties": {
                "message_id": {
                    "type": "string",
                    "description": "要撤回的 bot 消息 ID。可为空；为空时尝试使用当前用户消息的回复目标。"
                },
                "reason": {
                    "type": "string",
                    "description": "撤回原因，用于审计日志，可为空。"
                }
            },
            "required": []
        }
    )
    async def recall_bot_message(
        self,
        event: KiraMessageBatchEvent,
        message_id: str = "",
        reason: str = "",
        **kwargs,
    ) -> str:
        if not self.tool_enabled:
            return "撤回失败：LLM 工具入口已在插件配置中关闭。"
        return await self._recall_from_event(
            event=event,
            message_id=message_id.strip() or None,
            source="llm_tool",
            reason=reason.strip() or "LLM 工具调用",
        )

    def _parse_command(self, text: str) -> tuple[Optional[str], str]:
        if not text:
            return None, ""
        parts = text.split(maxsplit=1)
        command = parts[0].strip().lower()
        if command not in COMMANDS:
            return None, ""
        reason = parts[1].strip() if len(parts) > 1 else ""
        return command, reason

    def _extract_text(self, event: KiraMessageEvent | KiraMessageBatchEvent) -> str:
        chain = self._get_latest_chain(event)
        return " ".join(
            item.text.strip()
            for item in chain
            if isinstance(item, Text) and item.text and item.text.strip()
        )

    async def _send_command_result(self, event: KiraMessageEvent, text: str):
        try:
            await self.ctx.message_processor.send_message_chain(
                session=self._get_sid(event),
                chain=MessageChain([Text(text)]),
            )
        except Exception as exc:
            logger.warning(f"[BotRecall] 发送命令结果失败：{exc}")

    async def _recall_from_event(
        self,
        event: KiraMessageEvent | KiraMessageBatchEvent,
        message_id: Optional[str],
        source: str,
        reason: str,
    ) -> str:
        sid = self._get_sid(event)
        operator_id = self._get_operator_id(event)
        audit_base = {
            "timestamp": int(time.time()),
            "source": source,
            "sid": sid,
            "operator_id": operator_id,
            "message_id": message_id or "",
            "reason": reason,
        }

        async def finish(ok: bool, message: str, detail: str = "") -> str:
            record = dict(audit_base)
            record.update({"ok": ok, "result": message, "detail": detail})
            await self._write_audit(record)
            return message

        if not self.admin_users:
            return await finish(False, "撤回失败：尚未配置管理员 QQ，请先在插件配置中填写 admin_users。")
        if operator_id not in self.admin_users:
            return await finish(False, f"撤回失败：当前用户 {operator_id or '未知'} 不是管理员。")

        adapter = self.ctx.adapter_mgr.get_adapter(self._get_adapter_name(event))
        if not adapter:
            return await finish(False, "撤回失败：找不到当前会话对应的适配器。")
        if str(getattr(adapter.info, "platform", "")).lower() != "qq":
            return await finish(False, "撤回失败：当前插件第一版仅支持 QQ/NapCat。")

        target_message_id = message_id or self._extract_reply_message_id(event)
        audit_base["message_id"] = target_message_id or ""
        if not target_message_id:
            return await finish(False, "撤回失败：请回复要撤回的 bot 消息后发送 /撤回，或由工具传入 message_id。")

        return await self._recall_qq_message(
            event=event,
            adapter=adapter,
            message_id=target_message_id,
            source=source,
            reason=reason,
            finish=finish,
        )

    async def _recall_qq_message(
        self,
        event: KiraMessageEvent | KiraMessageBatchEvent,
        adapter: Any,
        message_id: str,
        source: str,
        reason: str,
        finish,
    ) -> str:
        client = adapter.get_client() if hasattr(adapter, "get_client") else None
        if not client or not hasattr(client, "send_action"):
            return await finish(False, "撤回失败：当前 QQ 适配器未暴露 NapCat send_action 能力。")

        try:
            message_resp = await self._get_qq_message(client, message_id)
        except Exception as exc:
            return await finish(False, f"撤回失败：获取目标消息时出错：{exc}")

        ok, message_data, detail = self._parse_get_msg_response(message_resp)
        if not ok:
            return await finish(False, f"撤回失败：无法获取目标消息。{detail}", self._compact(message_resp))

        if self.verify_bot_sender:
            bot_id = self._get_bot_id(event, adapter)
            sender_id = self._get_message_sender_id(message_data)
            if not bot_id:
                return await finish(False, "撤回失败：无法确认当前 bot 账号，已阻止撤回。")
            if sender_id != bot_id:
                return await finish(False, "撤回失败：目标消息不是当前 bot 发送的，已阻止撤回。")

        if self.strict_session_check:
            valid, session_detail = self._validate_message_session(event, message_data)
            if not valid:
                return await finish(False, f"撤回失败：{session_detail}")

        try:
            delete_resp = await client.send_action("delete_msg", {"message_id": message_id})
        except Exception as exc:
            return await finish(False, f"撤回失败：调用 NapCat delete_msg 时出错：{exc}")

        if self._is_action_ok(delete_resp):
            logger.info(
                f"[BotRecall] 撤回成功 source={source} sid={self._get_sid(event)} "
                f"message_id={message_id} reason={reason}"
            )
            return await finish(True, f"撤回成功：已撤回 bot 消息 {message_id}。", self._compact(delete_resp))

        return await finish(
            False,
            f"撤回失败：NapCat 拒绝撤回消息 {message_id}。",
            self._compact(delete_resp),
        )

    async def _get_qq_message(self, client: Any, message_id: str) -> dict:
        if hasattr(client, "get_msg"):
            return await client.get_msg(message_id)
        return await client.send_action("get_msg", {"message_id": message_id})

    def _parse_get_msg_response(self, response: Any) -> tuple[bool, dict[str, Any], str]:
        if not isinstance(response, dict):
            return False, {}, "NapCat 返回内容不是字典。"
        if not self._is_action_ok(response):
            return False, {}, f"NapCat 返回失败：{self._compact(response)}"
        data = response.get("data") or {}
        if not isinstance(data, dict):
            return False, {}, "NapCat 返回的 data 字段不是字典。"
        return True, data, ""

    def _is_action_ok(self, response: Any) -> bool:
        if not isinstance(response, dict):
            return False
        status = response.get("status")
        retcode = response.get("retcode")
        return status == "ok" or retcode == 0

    def _validate_message_session(
        self,
        event: KiraMessageEvent | KiraMessageBatchEvent,
        message_data: dict[str, Any],
    ) -> tuple[bool, str]:
        sid = self._get_sid(event)
        parts = sid.split(":")
        if len(parts) != 3:
            return False, f"当前会话标识异常：{sid}"
        _adapter_name, session_type, session_id = parts
        message_type = str(message_data.get("message_type") or "").lower()

        if session_type == "gm":
            if message_type and message_type not in {"group", "group_msg", "gm"}:
                return False, "目标消息不是群聊消息。"
            group_id = message_data.get("group_id")
            if group_id is None:
                group = message_data.get("group") or {}
                group_id = group.get("group_id") if isinstance(group, dict) else None
            if group_id is None:
                return False, "NapCat 未返回目标消息群号，无法确认所属会话。"
            if str(group_id) != str(session_id):
                return False, f"目标消息属于群 {group_id}，不是当前群 {session_id}。"
            return True, ""

        if session_type == "dm":
            if message_type and message_type not in {"private", "friend", "dm"}:
                return False, "目标消息不是私聊消息。"
            peer_candidates = [
                message_data.get("target_id"),
                message_data.get("peer_id"),
                message_data.get("receiver_id"),
                message_data.get("to_user_id"),
            ]
            peer_candidates = [str(value) for value in peer_candidates if value is not None]
            if peer_candidates and str(session_id) not in peer_candidates:
                return False, f"目标私聊消息不属于当前会话 {session_id}。"
            return True, ""

        return False, f"不支持的会话类型：{session_type}"

    def _get_latest_chain(self, event: KiraMessageEvent | KiraMessageBatchEvent) -> MessageChain:
        if isinstance(event, KiraMessageEvent):
            return event.message.chain
        if event.messages:
            return event.messages[-1].chain
        return MessageChain()

    def _extract_reply_message_id(self, event: KiraMessageEvent | KiraMessageBatchEvent) -> Optional[str]:
        for item in self._get_latest_chain(event):
            if isinstance(item, Reply) and item.message_id:
                return str(item.message_id)
        return None

    def _get_sid(self, event: KiraMessageEvent | KiraMessageBatchEvent) -> str:
        session = getattr(event, "session", None)
        sid = getattr(session, "sid", None)
        if sid:
            return str(sid)
        fallback_sid = getattr(event, "sid", None)
        return str(fallback_sid or "")

    def _get_operator_id(self, event: KiraMessageEvent | KiraMessageBatchEvent) -> str:
        message = self._get_latest_message(event)
        sender = getattr(message, "sender", None)
        user_id = getattr(sender, "user_id", "")
        return str(user_id or "")

    def _get_adapter_name(self, event: KiraMessageEvent | KiraMessageBatchEvent) -> str:
        adapter_info = getattr(event, "adapter", None)
        return str(getattr(adapter_info, "name", "") or "")

    def _get_latest_message(self, event: KiraMessageEvent | KiraMessageBatchEvent):
        if isinstance(event, KiraMessageEvent):
            return event.message
        if event.messages:
            return event.messages[-1]
        return None

    def _get_bot_id(self, event: KiraMessageEvent | KiraMessageBatchEvent, adapter: Any) -> str:
        message = self._get_latest_message(event)
        bot_id = str(getattr(message, "self_id", "") or "")
        if not bot_id and hasattr(event, "self_id"):
            try:
                bot_id = str(getattr(event, "self_id") or "")
            except Exception:
                bot_id = ""
        config = getattr(adapter, "config", {}) or {}
        return bot_id or str(config.get("bot_pid") or config.get("self_id") or "")

    def _get_message_sender_id(self, message_data: dict[str, Any]) -> str:
        sender = message_data.get("sender") or {}
        sender_id = message_data.get("user_id")
        if sender_id is None and isinstance(sender, dict):
            sender_id = sender.get("user_id")
        return str(sender_id or "")

    async def _write_audit(self, record: dict[str, Any]):
        if not self.audit_log_enabled:
            return
        try:
            await asyncio.to_thread(self._write_audit_sync, record)
        except Exception as exc:
            logger.warning(f"[BotRecall] 写入审计日志失败：{exc}")

    def _write_audit_sync(self, record: dict[str, Any]):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with self.audit_path.open("a", encoding="utf-8") as file:
            file.write(line + "\n")

    def _compact(self, value: Any, max_len: int = 600) -> str:
        try:
            text = json.dumps(value, ensure_ascii=False)
        except Exception:
            text = str(value)
        if len(text) > max_len:
            return text[:max_len] + "...(已截断)"
        return text
