import re
from typing import Any

import httpx
from nonebot import logger, on_command
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.exception import MatcherException
from nonebot.params import CommandArg


API_URL = "https://prts.wiki/api.php"
MAP_PREVIEW_BASE = "https://torappu.prts.wiki/assets/map_preview"

HEADERS = {
    "User-Agent": "qqbot-prts-helper/0.1",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

REQUEST_TIMEOUT = 20.0


prts = on_command("prts", aliases={"PRTS"}, priority=5, block=True)


async def get_json(client: httpx.AsyncClient, params: dict[str, Any]) -> dict[str, Any]:
    response = await client.get(API_URL, params=params)
    response.raise_for_status()
    return response.json()


async def resolve_page_title(client: httpx.AsyncClient, keyword: str) -> str | None:
    """
    把用户输入解析成 PRTS 页面标题。

    支持 MediaWiki 重定向，例如：
    42 -> 史尔特尔
    1-7 -> 1-7 暴君
    """
    params = {
        "action": "query",
        "titles": keyword,
        "redirects": 1,
        "format": "json",
        "formatversion": 2,
    }

    data = await get_json(client, params)
    pages = data.get("query", {}).get("pages", [])

    if not pages:
        return None

    page = pages[0]

    if page.get("missing"):
        return None

    return page.get("title")


async def fetch_page_wikitext(client: httpx.AsyncClient, title: str) -> str | None:
    """
    获取页面源码 wikitext。
    干员页面判断、基础档案提取都依赖这个。
    """
    params = {
        "action": "query",
        "prop": "revisions",
        "titles": title,
        "rvprop": "content",
        "rvslots": "main",
        "format": "json",
        "formatversion": 2,
    }

    data = await get_json(client, params)
    pages = data.get("query", {}).get("pages", [])

    if not pages:
        return None

    page = pages[0]

    if page.get("missing"):
        return None

    revisions = page.get("revisions", [])

    if not revisions:
        return None

    return revisions[0].get("slots", {}).get("main", {}).get("content")


def is_operator_page(wikitext: str) -> bool:
    """
    判断页面是不是干员页面。

    这是基于我们实际探测到的 PRTS 干员页面结构：
    真正的干员页面里会出现 {{干员页面名 ...}} 和 |干员名=...
    """
    return "{{干员页面名" in wikitext and "|干员名=" in wikitext


async def resolve_operator(client: httpx.AsyncClient, keyword: str) -> tuple[str, str] | None:
    """
    尝试把用户输入解析成干员页面。

    返回：
    (干员页面标题, 页面 wikitext)

    如果不是干员页面，返回 None。
    """
    title = await resolve_page_title(client, keyword)

    if not title:
        return None

    wikitext = await fetch_page_wikitext(client, title)

    if not wikitext:
        return None

    if not is_operator_page(wikitext):
        return None

    return title, wikitext


def extract_basic_archive_text(wikitext: str) -> str | None:
    """
    从 {{人员档案 ...}} 里提取 |档案1文本= 的内容。

    目前已验证 PRTS 干员页面里的基础档案大致是：

    {{人员档案
    |档案1=基础档案
    |档案1条件=初始开放
    |档案1文本=【代号】史尔特尔
    【性别】女
    ...
    """
    marker = "{{人员档案"
    start = wikitext.find(marker)

    if start == -1:
        return None

    block = wikitext[start:start + 8000]

    match = re.search(
        r"\|档案1文本=(.*?)(?=\n\|档案2(?:=|条件=|文本=)|\n}}\s*)",
        block,
        flags=re.S,
    )

    if not match:
        return None

    text = match.group(1).strip()

    text = text.replace("<br>", "\n")
    text = text.replace("<br/>", "\n")
    text = text.replace("<br />", "\n")

    return clean_wiki_text(text)


def clean_wiki_text(text: str) -> str:
    """
    对基础档案文本做轻量清理。
    不做复杂 wikitext 解析，只处理常见情况。
    """
    text = text.replace("'''", "")

    # [[页面|显示文本]] -> 显示文本
    text = re.sub(r"\[\[[^|\]]+\|([^\]]+)\]\]", r"\1", text)

    # [[页面]] -> 页面
    text = re.sub(r"\[\[([^\]]+)\]\]", r"\1", text)

    # 去掉简单 HTML 标签
    text = re.sub(r"<[^>]+>", "", text)

    return text.strip()


def parse_archive_fields(archive_text: str) -> dict[str, str]:
    """
    把这种格式：

    【代号】史尔特尔
    【性别】女
    【矿石病感染情况】
    参照医学检测报告，确认为感染者。

    转成字典。
    """
    fields: dict[str, str] = {}

    matches = list(re.finditer(r"【([^】]+)】", archive_text))

    for index, match in enumerate(matches):
        key = match.group(1).strip()

        value_start = match.end()
        value_end = matches[index + 1].start() if index + 1 < len(matches) else len(archive_text)

        value = archive_text[value_start:value_end].strip()
        value = re.sub(r"\s*\n\s*", "\n", value).strip()

        fields[key] = value

    return fields


def format_basic_archive(title: str, fields: dict[str, str]) -> str:
    preferred_order = [
        "代号",
        "性别",
        "战斗经验",
        "出身地",
        "生日",
        "种族",
        "身高",
        "矿石病感染情况",
    ]

    lines = [
        f"{title} - 基础档案",
        "",
    ]

    for key in preferred_order:
        if key in fields:
            lines.append(f"{key}：{fields[key]}")

    for key, value in fields.items():
        if key not in preferred_order:
            lines.append(f"{key}：{value}")

    return "\n".join(lines).strip()


def is_operator_illustration_filename(filename: str, operator_name: str) -> bool:
    """
    判断文件名是不是该干员的立绘文件。

    支持：
    立绘_史尔特尔.png
    立绘_史尔特尔_1.png
    立绘_史尔特尔_2.png
    立绘_史尔特尔_skin1.png
    立绘_史尔特尔_skin2.png
    """
    escaped_name = re.escape(operator_name)
    pattern = rf"^立绘_{escaped_name}(?:_(?:\d+|skin\d+))?\.png$"

    return re.fullmatch(pattern, filename) is not None


def classify_illustration_name(filename: str, operator_name: str) -> str:
    base = filename.removesuffix(".png")
    prefix = f"立绘_{operator_name}"
    suffix = base.removeprefix(prefix)

    if suffix == "":
        return "基础/默认立绘"

    if suffix == "_1":
        return "精一立绘"

    if suffix == "_2":
        return "精二立绘"

    skin_match = re.fullmatch(r"_skin(\d+)", suffix)

    if skin_match:
        return f"皮肤立绘 skin{skin_match.group(1)}"

    return f"未知类型：{suffix}"


def illustration_rank(filename: str, operator_name: str) -> int:
    """
    默认立绘排序规则：

    1. 立绘_干员名.png
    2. 立绘_干员名_1.png
    3. 立绘_干员名_2.png
    4. 立绘_干员名_skin1.png
    5. 立绘_干员名_skin2.png
    """
    base = filename.removesuffix(".png")
    prefix = f"立绘_{operator_name}"
    suffix = base.removeprefix(prefix)

    if suffix == "":
        return 0

    if suffix == "_1":
        return 10

    if suffix == "_2":
        return 20

    skin_match = re.fullmatch(r"_skin(\d+)", suffix)

    if skin_match:
        return 100 + int(skin_match.group(1))

    return 1000


async def list_operator_illustrations(
    client: httpx.AsyncClient,
    operator_name: str,
) -> list[dict[str, Any]]:
    """
    通过 MediaWiki allimages 查询该干员的立绘文件。

    这里只用文件名前缀：
    立绘_干员名

    不手动拼 media.prts.wiki 的 /6/69/ 这种路径。
    """
    prefix = f"立绘_{operator_name}"

    params = {
        "action": "query",
        "list": "allimages",
        "aiprefix": prefix,
        "ailimit": 100,
        "aiprop": "url|size|mime",
        "format": "json",
        "formatversion": 2,
    }

    data = await get_json(client, params)
    images = data.get("query", {}).get("allimages", [])

    results: list[dict[str, Any]] = []

    for item in images:
        name = item.get("name", "")

        if not is_operator_illustration_filename(name, operator_name):
            continue

        results.append(
            {
                "name": name,
                "url": item.get("url", ""),
                "mime": item.get("mime", ""),
                "width": item.get("width"),
                "height": item.get("height"),
                "kind": classify_illustration_name(name, operator_name),
                "rank": illustration_rank(name, operator_name),
            }
        )

    results.sort(key=lambda x: x["rank"])
    return results


def pick_default_illustration(images: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not images:
        return None

    return images[0]


async def query_operator(client: httpx.AsyncClient, keyword: str) -> tuple[str, str | None]:
    """
    查询干员。

    返回：
    (基础档案文本, 默认立绘 URL 或 None)
    """
    resolved = await resolve_operator(client, keyword)

    if not resolved:
        raise ValueError("not_operator")

    title, wikitext = resolved

    archive_text = extract_basic_archive_text(wikitext)

    if not archive_text:
        raise ValueError("profile_not_found")

    fields = parse_archive_fields(archive_text)

    if not fields:
        raise ValueError("profile_parse_failed")

    profile_message = format_basic_archive(title, fields)

    images = await list_operator_illustrations(client, title)
    default_image = pick_default_illustration(images)

    image_url = default_image["url"] if default_image else None

    logger.info(
        f"PRTS 干员查询成功：keyword={keyword}, title={title}, "
        f"image={default_image['name'] if default_image else None}"
    )

    return profile_message, image_url

def extract_template_field(wikitext: str, field_name: str) -> str | None:
    """
    提取模板字段，例如：

    |关卡代号=WD-TR-1
    |关卡名=空援应对训练
    |关卡id=act18d0_tr01
    """
    pattern = rf"\|{re.escape(field_name)}\s*=\s*([^\n|]+)"
    match = re.search(pattern, wikitext)

    if not match:
        return None

    return match.group(1).strip()


def is_stage_page(wikitext: str) -> bool:
    """
    判断页面是不是关卡页面。

    目前基于我们实际探测到的 PRTS 关卡页面结构：
    {{普通关卡信息
    |关卡代号=...
    |关卡名=...
    |关卡id=...
    """
    return (
        "|关卡代号=" in wikitext
        and "|关卡名=" in wikitext
        and "|关卡id=" in wikitext
    )


def extract_stage_info(wikitext: str) -> dict[str, str] | None:
    """
    从关卡页面 wikitext 中提取关卡信息。
    """
    stage_code = extract_template_field(wikitext, "关卡代号")
    stage_name = extract_template_field(wikitext, "关卡名")
    stage_id = extract_template_field(wikitext, "关卡id")

    if not stage_code or not stage_name or not stage_id:
        return None

    info = {
        "关卡代号": stage_code,
        "关卡名": stage_name,
        "关卡id": stage_id,
    }

    optional_field_names = [
        "关卡类型",
        "关卡难度",
        "推荐等级",
        "所属区域",
        "部署上限",
        "初始COST",
        "COST上限",
    ]

    for field_name in optional_field_names:
        value = extract_template_field(wikitext, field_name)

        if value:
            info[field_name] = clean_wiki_text(value)

    return info


def build_stage_map_url(stage_id: str) -> str:
    """
    用关卡 id 构造地图预览图 URL。

    例如：
    act18d0_tr01 ->
    https://torappu.prts.wiki/assets/map_preview/act18d0_tr01.png
    """
    return f"{MAP_PREVIEW_BASE}/{stage_id}.png"


async def check_image_url(client: httpx.AsyncClient, url: str) -> bool:
    """
    检查图片 URL 是否可访问。

    使用 Range 减少流量。
    """
    headers = dict(HEADERS)
    headers["Range"] = "bytes=0-16"

    response = await client.get(url, headers=headers)

    if response.status_code not in (200, 206):
        return False

    content_type = response.headers.get("content-type", "")

    return content_type.startswith("image/")


async def resolve_stage(client: httpx.AsyncClient, keyword: str) -> tuple[str, dict[str, str], str | None] | None:
    """
    尝试把用户输入解析成关卡页面。

    返回：
    (页面标题, 关卡信息, 地图 URL 或 None)
    """
    title = await resolve_page_title(client, keyword)

    if not title:
        return None

    wikitext = await fetch_page_wikitext(client, title)

    if not wikitext:
        return None

    if not is_stage_page(wikitext):
        return None

    info = extract_stage_info(wikitext)

    if not info:
        return None

    map_url = build_stage_map_url(info["关卡id"])
    map_exists = await check_image_url(client, map_url)

    logger.info(
        f"PRTS 关卡查询：keyword={keyword}, title={title}, "
        f"stage_id={info['关卡id']}, map_exists={map_exists}"
    )

    return title, info, map_url if map_exists else None


def format_stage_info(title: str, info: dict[str, str]) -> str:
    """
    格式化关卡信息文本。
    """
    lines = [
        f"{info['关卡代号']} {info['关卡名']}",
        "",
        f"页面：{title}",
        f"关卡ID：{info['关卡id']}",
    ]

    for key in [
        "关卡类型",
        "关卡难度",
        "推荐等级",
        "所属区域",
        "部署上限",
        "初始COST",
        "COST上限",
    ]:
        if key in info:
            lines.append(f"{key}：{info[key]}")

    return "\n".join(lines).strip()


async def query_stage(client: httpx.AsyncClient, keyword: str) -> tuple[str, str | None]:
    """
    查询关卡。

    返回：
    (关卡信息文本, 地图 URL 或 None)
    """
    resolved = await resolve_stage(client, keyword)

    if not resolved:
        raise ValueError("not_stage")

    title, info, map_url = resolved

    stage_message = format_stage_info(title, info)

    return stage_message, map_url

@prts.handle()
async def handle_prts(args: Message = CommandArg()):
    keyword = args.extract_plain_text().strip()

    if not keyword:
        await prts.finish(
            "用法：/prts 关键词\n"
            "例如：\n"
            "/prts 能天使\n"
            "/prts 42\n"
            "/prts 1-7\n"
            "/prts 神出鬼没"
        )

    async with httpx.AsyncClient(
        headers=HEADERS,
        timeout=REQUEST_TIMEOUT,
        follow_redirects=True,
    ) as client:
        try:
            # 第一优先级：干员查询
            try:
                profile_message, image_url = await query_operator(client, keyword)

                reply = Message()

                if image_url:
                    reply += MessageSegment.image(file=image_url)
                    reply += MessageSegment.text("\n")

                reply += MessageSegment.text(profile_message)

                await prts.finish(reply)

            except ValueError as e:
                reason = str(e)

                # 只有“不是干员页面”时，才继续尝试关卡查询。
                # 如果已经识别为干员，但档案解析失败，就不要误走关卡。
                if reason != "not_operator":
                    if reason == "profile_not_found":
                        await prts.finish(f"找到了「{keyword}」对应的干员页面，但没有提取到基础档案。")

                    if reason == "profile_parse_failed":
                        await prts.finish(f"找到了「{keyword}」对应的干员页面，但基础档案解析失败。")

                    await prts.finish("PRTS 干员查询失败。")

            # 第二优先级：关卡查询
            try:
                stage_message, map_url = await query_stage(client, keyword)

                reply = Message()

                if map_url:
                    reply += MessageSegment.image(file=map_url)
                    reply += MessageSegment.text("\n")
                else:
                    reply += MessageSegment.text("找到了关卡页面，但地图图片暂时无法访问。\n\n")

                reply += MessageSegment.text(stage_message)

                await prts.finish(reply)

            except ValueError as e:
                reason = str(e)

                if reason == "not_stage":
                    await prts.finish(
                        f"暂时没有把「{keyword}」识别为已支持的干员或关卡页面。\n"
                        "目前支持：干员基础档案 + 默认立绘、关卡地图。"
                    )

                await prts.finish("PRTS 关卡查询失败。")

        except MatcherException:
            raise

        except httpx.TimeoutException:
            await prts.finish("PRTS 查询超时，请稍后再试。")

        except httpx.HTTPStatusError as e:
            await prts.finish(f"PRTS 返回异常状态码：{e.response.status_code}")

        except Exception as e:
            logger.exception(f"PRTS 查询失败：{type(e).__name__}: {e}")
            await prts.finish("PRTS 查询失败，可能是网络或接口临时异常。")