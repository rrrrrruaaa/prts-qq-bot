import asyncio
import json
import logging
import re
import time
from copy import deepcopy
from pathlib import Path
from typing import Any

MAX_HISTORY_MESSAGES = 12
logger = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parents[3]
HISTORY_FILE = PROJECT_ROOT / "data" / "conversation_history.json"
GROUP_MEMORY_FILE = PROJECT_ROOT / "data" / "group_user_memory.json"


def load_conversation_history() -> dict[str, list[dict[str, str]]]:
    if not HISTORY_FILE.exists():
        return {}

    try:
        data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning(f"读取对话历史失败，将使用空历史：{type(e).__name__}: {e}")
        return {}

    if not isinstance(data, dict):
        logger.warning("对话历史文件格式不是字典，将使用空历史。")
        return {}

    history: dict[str, list[dict[str, str]]] = {}
    for session_key, messages in data.items():
        if not isinstance(session_key, str) or not isinstance(messages, list):
            continue

        valid_messages: list[dict[str, str]] = []
        for message in messages[-MAX_HISTORY_MESSAGES:]:
            if not isinstance(message, dict):
                continue

            role = message.get("role")
            content = message.get("content")
            if role not in {"user", "assistant"} or not isinstance(content, str):
                continue

            # speaker/target/message_id 是新增字段；旧记录没有这些字段也能继续加载。
            normalized = {"role": role, "content": content}
            for field in ("speaker", "target", "message_id"):
                value = message.get(field)
                if isinstance(value, str) and value:
                    normalized[field] = value
            valid_messages.append(normalized)

        if valid_messages:
            history[session_key] = valid_messages

    return history


def _load_group_memory() -> dict[str, Any]:
    if not GROUP_MEMORY_FILE.exists():
        return {"groups": {}}

    try:
        data = json.loads(GROUP_MEMORY_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning(f"读取群用户记忆失败，将使用空状态：{type(e).__name__}: {e}")
        return {"groups": {}}

    if not isinstance(data, dict) or not isinstance(data.get("groups"), dict):
        logger.warning("群用户记忆格式无效，将使用空状态。")
        return {"groups": {}}
    return data


conversation_history = load_conversation_history()
group_memory = _load_group_memory()

_history_write_lock = asyncio.Lock()
_memory_lock = asyncio.Lock()
_session_locks: dict[str, asyncio.Lock] = {}
_impression_locks: dict[tuple[str, str], asyncio.Lock] = {}


def get_session_lock(session_key: str) -> asyncio.Lock:
    return _session_locks.setdefault(session_key, asyncio.Lock())


def get_impression_lock(group_id: str, user_id: str) -> asyncio.Lock:
    return _impression_locks.setdefault((group_id, user_id), asyncio.Lock())


def allocate_speaker_key(group_state: dict[str, Any], user_id: str) -> tuple[str, bool]:
    """为纯字典状态分配短编号，返回 (编号, 是否新分配)。"""
    speaker_map = group_state.get("speaker_map")
    if not isinstance(speaker_map, dict):
        speaker_map = {}
        group_state["speaker_map"] = speaker_map
    existing = speaker_map.get(user_id)
    if isinstance(existing, str) and existing:
        return existing, False

    next_index = group_state.get("next_speaker_index", 1)
    if not isinstance(next_index, int) or next_index < 1:
        next_index = 1

    used_keys = {value for value in speaker_map.values() if isinstance(value, str)}
    speaker_key = f"u{next_index}"
    while speaker_key in used_keys:
        next_index += 1
        speaker_key = f"u{next_index}"
    speaker_map[user_id] = speaker_key
    group_state["next_speaker_index"] = next_index + 1
    return speaker_key, True


def _get_group_state(group_id: str) -> dict[str, Any]:
    groups = group_memory.setdefault("groups", {})
    state = groups.get(group_id)
    if not isinstance(state, dict):
        state = {"speaker_map": {}, "next_speaker_index": 1, "impressions": {}}
        groups[group_id] = state
    if not isinstance(state.get("impressions"), dict):
        state["impressions"] = {}
    return state


def _safe_nonnegative_int(value: object) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def redact_sensitive_text(text: str) -> str:
    """待总结副本不保存明显的凭据和联系方式。聊天历史仍沿用原行为。"""
    redacted = re.sub(
        r"(?i)(api[_ -]?key|access[_ -]?token|token|password|密码|口令|验证码)"
        r"\s*[:=：]\s*[^\s,，;；]+",
        r"\1：[已隐藏]",
        text,
    )
    redacted = re.sub(r"(?<!\d)1[3-9]\d{9}(?!\d)", "[联系方式已隐藏]", redacted)
    redacted = re.sub(
        r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
        "[邮箱已隐藏]",
        redacted,
    )
    return redacted


def _atomic_write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_file = path.with_suffix(path.suffix + ".tmp")
    temp_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp_file.replace(path)


async def save_conversation_history() -> None:
    async with _history_write_lock:
        try:
            _atomic_write_json(HISTORY_FILE, conversation_history)
        except Exception as e:
            logger.warning(f"保存对话历史失败：{type(e).__name__}: {e}")


async def _save_group_memory_locked() -> None:
    try:
        _atomic_write_json(GROUP_MEMORY_FILE, group_memory)
    except Exception as e:
        logger.warning(f"保存群用户记忆失败：{type(e).__name__}: {e}")
        raise


async def get_or_create_speaker_key(group_id: str, user_id: str) -> str:
    async with _memory_lock:
        memory_before = deepcopy(group_memory)
        try:
            group_state = _get_group_state(group_id)
            speaker_key, created = allocate_speaker_key(group_state, user_id)
            if created:
                await _save_group_memory_locked()
            return speaker_key
        except Exception:
            group_memory.clear()
            group_memory.update(memory_before)
            raise


def get_related_speaker_keys(
    history: list[dict[str, str]], current_speaker: str
) -> set[str]:
    related = {current_speaker}
    for message in history[-MAX_HISTORY_MESSAGES:]:
        for field in ("speaker", "target"):
            value = message.get(field)
            if isinstance(value, str) and value.startswith("u"):
                related.add(value)
    return related


async def get_impressions_for_speakers(
    group_id: str, speaker_keys: set[str]
) -> dict[str, dict[str, str]]:
    async with _memory_lock:
        group_state = _get_group_state(group_id)
        reverse_map = {
            speaker: user_id
            for user_id, speaker in group_state.get("speaker_map", {}).items()
            if isinstance(user_id, str) and isinstance(speaker, str)
        }
        impressions = group_state.get("impressions", {})
        result: dict[str, dict[str, str]] = {}

        for speaker_key in speaker_keys:
            user_id = reverse_map.get(speaker_key)
            record = impressions.get(user_id) if user_id else None
            if not isinstance(record, dict) or not record.get("last_updated_at"):
                continue
            result[speaker_key] = {
                "long_term": str(record.get("long_term", "")),
                "recent": str(record.get("recent", "")),
            }
        return result


def _new_impression_record() -> dict[str, Any]:
    return {
        "long_term": "",
        "recent": "",
        "pending_interactions": [],
        "pending_user_message_count": 0,
        "total_user_message_count": 0,
        "last_updated_at": 0,
        "last_summarized_message_id": None,
    }


async def append_pending_interaction(
    group_id: str,
    user_id: str,
    message_id: str,
    user_message: str,
    assistant_reply: str,
    timestamp: int,
) -> None:
    async with _memory_lock:
        memory_before = deepcopy(group_memory)
        try:
            group_state = _get_group_state(group_id)
            impressions = group_state.setdefault("impressions", {})
            record = impressions.get(user_id)
            if not isinstance(record, dict):
                record = _new_impression_record()
                impressions[user_id] = record
            pending = record.setdefault("pending_interactions", [])
            if not isinstance(pending, list):
                pending = []
                record["pending_interactions"] = pending
            pending.append(
                {
                    "message_id": message_id,
                    "user_message": redact_sensitive_text(user_message),
                    "assistant_reply": redact_sensitive_text(assistant_reply),
                    "timestamp": timestamp,
                }
            )
            record["pending_user_message_count"] = _safe_nonnegative_int(
                record.get("pending_user_message_count", 0)
            ) + 1
            record["total_user_message_count"] = _safe_nonnegative_int(
                record.get("total_user_message_count", 0)
            ) + 1
            await _save_group_memory_locked()
        except Exception:
            group_memory.clear()
            group_memory.update(memory_before)
            raise


def should_update_impression_record(record: dict[str, Any] | None) -> bool:
    if not record:
        return False
    pending_count = _safe_nonnegative_int(record.get("pending_user_message_count", 0))
    if pending_count < 1:
        return False
    return not bool(record.get("last_updated_at")) or pending_count >= 6


async def prepare_impression_snapshot(
    group_id: str, user_id: str
) -> dict[str, Any] | None:
    async with _memory_lock:
        record = _get_group_state(group_id).get("impressions", {}).get(user_id)
        if not isinstance(record, dict) or not should_update_impression_record(record):
            return None
        pending = record.get("pending_interactions", [])
        if not isinstance(pending, list) or not pending:
            return None
        return {
            "long_term": str(record.get("long_term", "")),
            "recent": str(record.get("recent", "")),
            "pending_interactions": deepcopy(pending),
        }


def remove_snapshot_interactions(
    pending: list[dict[str, Any]], snapshot: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], int]:
    snapshot_ids = {
        str(item.get("message_id"))
        for item in snapshot
        if isinstance(item, dict) and item.get("message_id") is not None
    }
    remaining = [
        item
        for item in pending
        if not isinstance(item, dict) or str(item.get("message_id")) not in snapshot_ids
    ]
    return remaining, len(pending) - len(remaining)


def apply_impression_update(
    record: dict[str, Any],
    snapshot: list[dict[str, Any]],
    long_term: str,
    recent: str,
    updated_at: int,
) -> None:
    """只提交快照覆盖的记录；总结期间新增的交互会继续留在 pending。"""
    pending = record.get("pending_interactions", [])
    if not isinstance(pending, list):
        pending = []
    remaining, removed_count = remove_snapshot_interactions(pending, snapshot)
    record["long_term"] = long_term
    record["recent"] = recent
    record["pending_interactions"] = remaining
    record["pending_user_message_count"] = max(
        0, _safe_nonnegative_int(record.get("pending_user_message_count", 0)) - removed_count
    )
    record["last_updated_at"] = updated_at
    if snapshot:
        record["last_summarized_message_id"] = str(
            snapshot[-1].get("message_id", "")
        )


async def commit_impression_update(
    group_id: str,
    user_id: str,
    snapshot: list[dict[str, Any]],
    long_term: str,
    recent: str,
) -> None:
    async with _memory_lock:
        memory_before = deepcopy(group_memory)
        try:
            impressions = _get_group_state(group_id)["impressions"]
            record = impressions.get(user_id)
            if not isinstance(record, dict):
                record = _new_impression_record()
                impressions[user_id] = record
            apply_impression_update(
                record, snapshot, long_term, recent, int(time.time())
            )
            await _save_group_memory_locked()
        except Exception:
            group_memory.clear()
            group_memory.update(memory_before)
            raise
