"""素材采集模块：官方 API 通道（通道 C）分页拉取素材库里的全部图文。

个人订阅号走这条路的原因：
  - 发布接口（freepublish/*）仅企业主体已认证账号可用，个人号报 48001；
  - 素材接口（batchget_material）历史上对未认证订阅号开放，
    用 AppID + AppSecret 即可调用，是个人号用官方 API 批量备份的现实路线。

注意：
  - 只列出素材库里还存在的图文：已删除素材的已发布文章不在列表中；
  - 一个 media_id 可能包含多篇图文（多图文消息），会展开成多篇文章；
  - 列表里某篇正文为空时，用 get_material 按 media_id 补取一次。
"""

from __future__ import annotations

import logging
import random
import time
from typing import Any

from .config import settings
from .dedup import normalize_link
from .official_client import OfficialClient

logger = logging.getLogger("dwechatword.material_fetcher")


def _news_item_to_meta(media_id: str, item: dict[str, Any],
                       fallback_time: int) -> dict[str, Any]:
    """把素材接口返回的一篇图文转成与通道 A 兼容的元数据。"""
    update_time = int(item.get("update_time") or fallback_time or 0)
    return {
        "media_id": media_id,
        "title": item.get("title", ""),
        "author": item.get("author", ""),
        "digest": item.get("digest", ""),
        "content_html": item.get("content", ""),
        "link": item.get("url", ""),
        "thumb_media_id": item.get("thumb_media_id", ""),
        # _write_index / parse_article 复用 create_time 字段
        "create_time": update_time,
        "update_time": update_time,
    }


def collect_material_articles(client: OfficialClient) -> list[dict[str, Any]]:
    """分页拉取素材库全部图文，展开多图文，返回元数据列表。"""
    page_size = settings.official_page_size
    all_articles: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    total: int | None = None
    offset = 0
    page = 0

    while True:
        page += 1
        if settings.max_pages and page > settings.max_pages:
            logger.info("达到最大页数限制 %s，停止翻页", settings.max_pages)
            break

        data = client.batchget_material(offset, page_size)
        if total is None:
            total = int(data.get("total_count", 0))
            logger.info("素材库共有 %s 篇图文，开始采集", total)

        items = data.get("item") or []
        if not items:
            logger.info("第 %s 页无更多数据，采集结束", page)
            break

        fresh = 0
        for item in items:
            media_id = item.get("media_id", "")
            content = item.get("content") or {}
            fallback_time = int(content.get("update_time")
                                or item.get("update_time") or 0)
            for news in content.get("news_item") or []:
                meta = _news_item_to_meta(media_id, news, fallback_time)
                if not meta["content_html"]:
                    # 列表正文为空：按 media_id 补取一次。
                    # 注意 get_material 的 news_item 在顶层，不在 content 里。
                    full = client.get_material(media_id)
                    news_list = (full.get("news_item")
                                 or (full.get("content") or {}).get("news_item")
                                 or [])
                    for alt in news_list:
                        if alt.get("title") == meta["title"]:
                            meta["content_html"] = alt.get("content", "")
                            break
                    else:
                        if news_list:
                            meta["content_html"] = news_list[0].get("content", "")
                if not meta["content_html"]:
                    logger.warning("文章《%s》正文为空，已跳过", meta["title"])
                    continue
                # 同一篇文章在素材库里可能以不同链接写法重复出现，按规范化链接去重
                key = normalize_link(meta["link"]) or f"{media_id}:{meta['title']}"
                if key in seen_urls:
                    continue
                seen_urls.add(key)
                all_articles.append(meta)
                fresh += 1

        logger.info("第 %s 页：获取 %s 篇（累计 %s/%s）",
                    page, fresh, len(all_articles), total or "?")

        offset += len(items)
        if total and offset >= total:
            break
        time.sleep(settings.official_interval + random.uniform(0, 1))

    return all_articles
