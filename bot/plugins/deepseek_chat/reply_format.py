import json
import re
from collections.abc import Awaitable, Callable


MAX_MESSAGES = 6
MAX_MESSAGE_LENGTH = 350
DEFAULT_FALLBACK_MESSAGE = "我刚刚有点没组织好语言，你可以再发我一次吗"


class ReplyFormatError(Exception):
    pass


def normalize_chat_message(message: str) -> str:
    # 只去掉单个结尾中文句号，保留“。。”这类表达沉默或无语的连续句号
    message = message.strip()

    if message.endswith("。") and not message.endswith("。。"):
        return message[:-1].rstrip()

    return message


def clean_model_output(raw: str) -> str:
    # 清理可能的 markdown 代码块外壳，保留内容
    text = raw.strip()

    code_block_match = re.fullmatch(
        r"```(?:json)?\s*(.*?)\s*```",
        text,
        flags=re.I | re.S,
    )

    if code_block_match:
        return code_block_match.group(1).strip()

    return text


def validate_reply_json(raw: str) -> list[str]:
    # 具体检查 JSON 内部结构，返回 messages 列表
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ReplyFormatError(f"不是合法 JSON：第 {e.lineno} 行第 {e.colno} 列，{e.msg}") from e

    if not isinstance(data, dict):
        raise ReplyFormatError("顶层结构必须是 JSON 对象")

    if "messages" not in data:
        raise ReplyFormatError("缺少 messages 字段")

    messages = data["messages"]

    if not isinstance(messages, list):
        raise ReplyFormatError("messages 必须是数组")

    if not messages:
        raise ReplyFormatError("messages 不能为空")

    if len(messages) > MAX_MESSAGES:
        raise ReplyFormatError(f"messages 最多只能有 {MAX_MESSAGES} 条")

    cleaned: list[str] = []

    for index, message in enumerate(messages):
        if not isinstance(message, str):
            raise ReplyFormatError(f"messages[{index}] 必须是字符串")

        message = normalize_chat_message(message)

        if not message:
            raise ReplyFormatError(f"messages[{index}] 不能为空")

        if len(message) > MAX_MESSAGE_LENGTH:
            raise ReplyFormatError(f"messages[{index}] 太长，超过 {MAX_MESSAGE_LENGTH} 字")

        cleaned.append(message)

    return cleaned


def normalize_messages(messages: object) -> list[str] | None:
    # 针对具体的 JSON 结构尝试在本地进行规范化，返回 messages 列表或 None
    if isinstance(messages, str):
        messages = [messages]

    if not isinstance(messages, list):
        return None

    normalized: list[str] = []

    for message in messages:
        if not isinstance(message, str):
            continue

        message = normalize_chat_message(message)

        if not message:
            continue

        if len(message) <= MAX_MESSAGE_LENGTH:
            normalized.append(message)
            continue

        remaining_slots = MAX_MESSAGES - len(normalized)

        if remaining_slots <= 0:
            break

        normalized.extend(
            fallback_split(
                message,
                max_len=MAX_MESSAGE_LENGTH,
                max_messages=remaining_slots,
            )
        )

    return normalized[:MAX_MESSAGES] or None


def local_repair(raw: str) -> str | None:
    # 尝试在本地修复 JSON 格式问题，返回修复后的 JSON 字符串或 None
    text = clean_model_output(raw)

    try:
        data = json.loads(text)
    except Exception:
        return None

    messages: list[str] | None = None

    if isinstance(data, dict):
        if "messages" in data:
            messages = normalize_messages(data["messages"])
        elif "message" in data:
            messages = normalize_messages(data["message"])
    elif isinstance(data, list):
        messages = normalize_messages(data)

    if not messages:
        return None

    return json.dumps({"messages": messages}, ensure_ascii=False)


def fallback_split(text: str, max_len: int = MAX_MESSAGE_LENGTH, max_messages: int = MAX_MESSAGES) -> list[str]:
    # 在无法修复时，尝试将文本拆分为多条消息，返回消息列表
    text = clean_model_output(text)

    if not text:
        return [DEFAULT_FALLBACK_MESSAGE]

    parts = re.split(r"(?<=[。！？!?；;])\s*|\n{2,}", text)
    result: list[str] = []
    buffer = ""

    for part in parts:
        part = normalize_chat_message(part)

        if not part:
            continue

        if len(buffer) + len(part) <= max_len:
            buffer += part
        else:
            if buffer:
                result.append(buffer)
            buffer = part

    if buffer:
        result.append(buffer)

    final: list[str] = []

    for message in result:
        while len(message) > max_len:
            final.append(message[:max_len])
            message = message[max_len:]

            if len(final) >= max_messages:
                return final

        if message:
            final.append(normalize_chat_message(message))

        if len(final) >= max_messages:
            break

    return final[:max_messages] or [DEFAULT_FALLBACK_MESSAGE]


async def parse_reply_with_repair(
    raw: str,
    repair_func: Callable[[str, str], Awaitable[str]] | None = None,
) -> list[str]:
    cleaned = clean_model_output(raw)

    try:
        return validate_reply_json(cleaned)
    except ReplyFormatError as e:
        first_error = str(e)

    repaired = local_repair(cleaned)

    if repaired is not None:
        try:
            return validate_reply_json(repaired)
        except ReplyFormatError:
            pass

    if repair_func is not None:
        try:
            repaired_raw = await repair_func(cleaned, first_error)
            repaired_raw = clean_model_output(repaired_raw)
            return validate_reply_json(repaired_raw)
        except Exception:
            pass

    return fallback_split(raw)
