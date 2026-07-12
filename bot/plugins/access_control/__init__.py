import json
from pathlib import Path

from nonebot import logger
from nonebot.exception import IgnoredException
from nonebot.message import event_preprocessor
from nonebot.adapters.onebot.v11 import (
    Event,
    PrivateMessageEvent,
    GroupMessageEvent,
)

PROJECT_ROOT = Path(__file__).resolve().parents[3]
ACCESS_CONTROL_CONFIG = PROJECT_ROOT / "config" / "access_control.json"


def parse_id_set(data: object, field_name: str) -> set[int]:
    if not isinstance(data, list):
        logger.warning(f"访问控制配置字段 {field_name} 不是列表，将按空列表处理。")
        return set()

    ids: set[int] = set()

    for item in data:
        try:
            ids.add(int(item))
        except (TypeError, ValueError):
            logger.warning(f"访问控制配置字段 {field_name} 包含无效 ID：{item!r}")

    return ids


def load_access_control_config() -> tuple[set[int], set[int]]:
    if not ACCESS_CONTROL_CONFIG.exists():
        logger.warning(f"访问控制配置文件不存在：{ACCESS_CONTROL_CONFIG}")
        return set(), set()

    try:
        data = json.loads(ACCESS_CONTROL_CONFIG.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning(f"读取访问控制配置失败，将拒绝所有私聊和群聊：{type(e).__name__}: {e}")
        return set(), set()

    if not isinstance(data, dict):
        logger.warning("访问控制配置文件格式不是 JSON 对象，将拒绝所有私聊和群聊。")
        return set(), set()

    allowed_users = parse_id_set(data.get("allowed_users", []), "allowed_users")
    allowed_groups = parse_id_set(data.get("allowed_groups", []), "allowed_groups")

    logger.info(
        f"访问控制配置加载完成：允许私聊用户 {len(allowed_users)} 个，"
        f"允许群聊 {len(allowed_groups)} 个。"
    )

    return allowed_users, allowed_groups


ALLOWED_USERS, ALLOWED_GROUPS = load_access_control_config()


@event_preprocessor
async def global_access_control(event: Event):
    if isinstance(event, PrivateMessageEvent):
        if event.user_id not in ALLOWED_USERS:
            logger.warning(f"拒绝私聊用户：{event.user_id}")
            raise IgnoredException("private user not allowed")

    elif isinstance(event, GroupMessageEvent):
        if event.group_id not in ALLOWED_GROUPS:
            logger.warning(f"拒绝群聊：{event.group_id}")
            raise IgnoredException("group not allowed")
