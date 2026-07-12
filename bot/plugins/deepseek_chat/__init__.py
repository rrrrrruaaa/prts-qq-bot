import asyncio
import json
import os
import random
from pathlib import Path

from dotenv import load_dotenv
from nonebot import logger, on_command
from nonebot.adapters.onebot.v11 import (
    GroupMessageEvent,
    Message,
    MessageEvent,
    PrivateMessageEvent,
)
from nonebot.params import CommandArg
from openai import AsyncOpenAI

from .group_memory import (
    MAX_HISTORY_MESSAGES,
    append_pending_interaction,
    commit_impression_update,
    conversation_history,
    get_impression_lock,
    get_impressions_for_speakers,
    get_or_create_speaker_key,
    get_related_speaker_keys,
    get_session_lock,
    prepare_impression_snapshot,
    save_conversation_history,
)
from .impression_format import validate_impression_json
from .prompt_builder import build_group_chat_messages, build_impression_user_prompt
from .reply_format import parse_reply_with_repair


load_dotenv()

REPLY_MAX_TOKENS = 1500
IMPRESSION_MAX_TOKENS = 600
PROJECT_ROOT = Path(__file__).resolve().parents[3]
PROMPT_CONFIG_FILE = PROJECT_ROOT / "config" / "deepseek_chat.json"


def normalize_prompt(value: object, field_name: str) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        prompt_parts = [part.strip() for part in value if isinstance(part, str)]
        return "\n".join(prompt_parts)
    logger.warning(f"DeepSeek prompt 配置字段 {field_name} 不是字符串或字符串列表。")
    return ""


def load_prompt_config() -> dict[str, str]:
    fields = (
        "system_prompt",
        "group_chat_system_prompt",
        "repair_system_prompt",
        "repair_user_prompt_template",
        "impression_system_prompt",
    )
    if not PROMPT_CONFIG_FILE.exists():
        logger.warning(f"DeepSeek prompt 配置文件不存在：{PROMPT_CONFIG_FILE}")
        return {field: "" for field in fields}

    try:
        data = json.loads(PROMPT_CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning(f"读取 DeepSeek prompt 配置失败：{type(e).__name__}: {e}")
        return {field: "" for field in fields}

    if not isinstance(data, dict):
        logger.warning("DeepSeek prompt 配置文件格式不是 JSON 对象。")
        return {field: "" for field in fields}
    return {field: normalize_prompt(data.get(field), field) for field in fields}


PROMPT_CONFIG = load_prompt_config()
SYSTEM_PROMPT = PROMPT_CONFIG["system_prompt"]
GROUP_CHAT_SYSTEM_PROMPT = PROMPT_CONFIG["group_chat_system_prompt"]
REPAIR_SYSTEM_PROMPT = PROMPT_CONFIG["repair_system_prompt"]
REPAIR_USER_PROMPT_TEMPLATE = PROMPT_CONFIG["repair_user_prompt_template"]
IMPRESSION_SYSTEM_PROMPT = PROMPT_CONFIG["impression_system_prompt"]

ai = on_command("ai", aliases={"deepseek"}, priority=10, block=True)
clear = on_command("clear", aliases={"清空上下文", "reset"}, priority=5, block=True)
ping = on_command("ping", priority=5, block=True)
help_cmd = on_command("help", aliases={"帮助"}, priority=5, block=True)

client = AsyncOpenAI(
    api_key=os.getenv("DEEPSEEK_API_KEY"),
    base_url="https://api.deepseek.com",
    timeout=30.0,
)
MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-v4-flash")


def get_session_key(event: MessageEvent) -> str:
    if isinstance(event, PrivateMessageEvent):
        return f"private:{event.user_id}"
    if isinstance(event, GroupMessageEvent):
        return f"group:{event.group_id}"
    return f"unknown:{event.get_session_id()}"


async def call_chat_model(messages: list[dict[str, str]]) -> str:
    response = await client.chat.completions.create(
        model=MODEL,
        messages=messages,
        response_format={"type": "json_object"},
        temperature=0.6,
        max_tokens=REPLY_MAX_TOKENS,
        stream=False,
    )
    return response.choices[0].message.content or ""


async def call_impression_model(user_prompt: str) -> str:
    if not IMPRESSION_SYSTEM_PROMPT:
        raise ValueError("impression system prompt is empty")
    response = await client.chat.completions.create(
        model=MODEL,
        messages=[
            {"role": "system", "content": IMPRESSION_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        response_format={"type": "json_object"},
        temperature=0.1,
        max_tokens=IMPRESSION_MAX_TOKENS,
        stream=False,
    )
    return response.choices[0].message.content or ""


async def repair_reply_by_deepseek(invalid_output: str, error_info: str) -> str:
    if not REPAIR_SYSTEM_PROMPT or not REPAIR_USER_PROMPT_TEMPLATE:
        raise ValueError("repair prompt is empty")
    repair_user_prompt = REPAIR_USER_PROMPT_TEMPLATE.format(
        error_info=error_info,
        invalid_output=invalid_output,
    )
    response = await client.chat.completions.create(
        model=MODEL,
        messages=[
            {"role": "system", "content": REPAIR_SYSTEM_PROMPT},
            {"role": "user", "content": repair_user_prompt},
        ],
        response_format={"type": "json_object"},
        temperature=0.1,
        max_tokens=REPLY_MAX_TOKENS,
        stream=False,
    )
    repaired = response.choices[0].message.content or ""
    logger.info("DeepSeek 回复 JSON 修复调用完成")
    return repaired


async def send_messages_with_delay(messages: list[str]) -> None:
    # 不能在最后一条使用 finish，否则后续印象记录与总结逻辑不会执行。
    for index, message in enumerate(messages):
        await ai.send(message)
        if index < len(messages) - 1:
            await asyncio.sleep(random.uniform(0.6, 1.5))


async def update_user_impression(
    group_id: str, user_id: str, speaker_key: str
) -> None:
    # 同一用户只允许一个总结任务运行；获得锁后重新判断，避免重复总结。
    async with get_impression_lock(group_id, user_id):
        snapshot_state = await prepare_impression_snapshot(group_id, user_id)
        if snapshot_state is None:
            return

        interactions = snapshot_state["pending_interactions"]
        prompt = build_impression_user_prompt(
            speaker_key,
            snapshot_state["long_term"],
            snapshot_state["recent"],
            interactions,
        )
        try:
            raw = await call_impression_model(prompt)
            impression = validate_impression_json(raw)
            await commit_impression_update(
                group_id,
                user_id,
                interactions,
                impression["long_term"],
                impression["recent"],
            )
            logger.info(f"用户印象更新成功：group={group_id}, speaker={speaker_key}")
        except Exception as e:
            # 聊天回复此时已经发出；失败时不修改旧印象，也不删除待总结记录。
            logger.warning(
                f"用户印象更新失败，将保留待总结记录：group={group_id}, "
                f"speaker={speaker_key}, error={type(e).__name__}: {e}"
            )


async def _handle_group_ai(event: GroupMessageEvent, question: str) -> None:
    group_id = str(event.group_id)
    user_id = str(event.user_id)
    session_key = get_session_key(event)
    message_id = str(event.message_id)
    timestamp = int(event.time)

    async with get_session_lock(session_key):
        speaker_key = await get_or_create_speaker_key(group_id, user_id)
        history = conversation_history.setdefault(session_key, [])
        history_before_request = list(history)
        user_entry = {
            "role": "user",
            "content": question,
            "speaker": speaker_key,
            "message_id": message_id,
        }
        history.append(user_entry)
        if len(history) > MAX_HISTORY_MESSAGES:
            del history[:-MAX_HISTORY_MESSAGES]

        related = get_related_speaker_keys(history, speaker_key)
        impressions = await get_impressions_for_speakers(group_id, related)
        messages = build_group_chat_messages(
            SYSTEM_PROMPT,
            GROUP_CHAT_SYSTEM_PROMPT,
            history,
            speaker_key,
            impressions,
        )

        try:
            raw_answer = await call_chat_model(messages)
            final_messages = await parse_reply_with_repair(
                raw_answer, repair_reply_by_deepseek
            )
        except Exception:
            # 恢复调用前的完整历史，避免追加时的截断误删旧消息。
            history[:] = history_before_request
            await save_conversation_history()
            raise

        assistant_content = json.dumps(
            {"messages": final_messages}, ensure_ascii=False
        )
        history.append(
            {
                "role": "assistant",
                "content": assistant_content,
                "target": speaker_key,
            }
        )
        if len(history) > MAX_HISTORY_MESSAGES:
            del history[:-MAX_HISTORY_MESSAGES]
        await save_conversation_history()

        logger.info(f"DeepSeek 调用成功，session={session_key}, speaker={speaker_key}")
        await send_messages_with_delay(final_messages)

        assistant_reply = "\n".join(final_messages)
        try:
            await append_pending_interaction(
                group_id,
                user_id,
                message_id,
                question,
                assistant_reply,
                timestamp,
            )
        except Exception as e:
            logger.warning(
                f"记录待总结交互失败，但聊天回复已完成：group={group_id}, "
                f"speaker={speaker_key}, error={type(e).__name__}: {e}"
            )
            return

    # 总结不占用群聊天锁；同一用户的独立锁仍能阻止重复总结。
    await update_user_impression(group_id, user_id, speaker_key)


async def _handle_private_ai(event: MessageEvent, question: str) -> None:
    session_key = get_session_key(event)
    async with get_session_lock(session_key):
        history = conversation_history.setdefault(session_key, [])
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            *history,
            {"role": "user", "content": question},
        ]
        raw_answer = await call_chat_model(messages)
        final_messages = await parse_reply_with_repair(
            raw_answer, repair_reply_by_deepseek
        )
        assistant_content = json.dumps(
            {"messages": final_messages}, ensure_ascii=False
        )
        history.append({"role": "user", "content": question})
        history.append({"role": "assistant", "content": assistant_content})
        if len(history) > MAX_HISTORY_MESSAGES:
            del history[:-MAX_HISTORY_MESSAGES]
        await save_conversation_history()

    logger.info(f"DeepSeek 调用成功，session={session_key}")
    await send_messages_with_delay(final_messages)


@ai.handle()
async def handle_ai(event: MessageEvent, args: Message = CommandArg()):
    question = args.extract_plain_text().strip()
    logger.info(f"deepseek_chat 插件被触发，问题长度：{len(question)}")
    if not question:
        await ai.finish("用法：/ai 你的问题")
    if not os.getenv("DEEPSEEK_API_KEY"):
        await ai.finish("DeepSeek API Key 没有读取到，请检查 .env 文件。")

    try:
        if isinstance(event, GroupMessageEvent):
            await _handle_group_ai(event, question)
        else:
            await _handle_private_ai(event, question)
    except Exception as e:
        logger.exception("调用 DeepSeek 失败")
        await ai.finish(f"调用 DeepSeek 失败：{type(e).__name__}: {e}")


@clear.handle()
async def handle_clear(event: MessageEvent):
    session_key = get_session_key(event)
    async with get_session_lock(session_key):
        if session_key in conversation_history:
            conversation_history.pop(session_key)
            await save_conversation_history()
    await clear.finish("当前会话上下文已清空。")


@ping.handle()
async def handle_ping():
    await ping.finish("pong")


@help_cmd.handle()
async def handle_help():
    await help_cmd.finish(
        "可用命令：\n"
        "/ai 问题 - 和机器人对话\n"
        "/clear - 清空当前会话上下文\n"
        "/ping - 检查机器人是否在线\n"
        "/prts - 搜索 PRTS 相关信息\n"
        "/help - 查看帮助"
    )
