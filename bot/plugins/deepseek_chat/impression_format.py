import json
import re

MAX_IMPRESSION_LENGTH = 200


class ImpressionFormatError(Exception):
    pass


def clean_impression_output(raw: str) -> str:
    """去除模型偶尔添加的 Markdown 代码块外壳。"""
    text = raw.strip()
    match = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, flags=re.I | re.S)
    return match.group(1).strip() if match else text


def validate_impression_json(raw: str) -> dict[str, str]:
    cleaned = clean_impression_output(raw)
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as e:
        raise ImpressionFormatError(
            f"不是合法 JSON：第 {e.lineno} 行第 {e.colno} 列，{e.msg}"
        ) from e

    if not isinstance(data, dict):
        raise ImpressionFormatError("顶层结构必须是 JSON 对象")
    if set(data) != {"long_term", "recent"}:
        raise ImpressionFormatError("必须且只能包含 long_term 和 recent 字段")

    result: dict[str, str] = {}
    for field in ("long_term", "recent"):
        value = data[field]
        if not isinstance(value, str):
            raise ImpressionFormatError(f"{field} 必须是字符串")
        value = value.strip()
        if not value:
            raise ImpressionFormatError(f"{field} 不能为空")
        if len(value) > MAX_IMPRESSION_LENGTH:
            raise ImpressionFormatError(
                f"{field} 太长，超过 {MAX_IMPRESSION_LENGTH} 字"
            )
        result[field] = value
    return result
