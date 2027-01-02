"""解析模块：抓取文章页 HTML，解析标题/发布时间/正文/图片。

输出的结构化块（Block）供 docx_writer 生成 Word。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import requests
from bs4 import BeautifulSoup, NavigableString, Tag

from .config import settings
from .exceptions import ParseError
from .images import store_image

logger = logging.getLogger("dwechatword.parser")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

BLOCK_TAGS = {"p", "h1", "h2", "h3", "h4", "h5", "h6",
              "blockquote", "li", "pre", "tr"}
INLINE_BOLD = {"strong", "b"}
INLINE_ITALIC = {"em", "i"}


@dataclass
class Run:
    text: str
    bold: bool = False
    italic: bool = False
    underline: bool = False


@dataclass
class Block:
    type: str                       # paragraph / heading / image / quote / list_item
    runs: list[Run] = field(default_factory=list)
    image_path: Path | None = None
    level: int = 1                  # 标题级别


@dataclass
class Article:
    title: str
    publish_time: str
    url: str
    digest: str = ""
    blocks: list[Block] = field(default_factory=list)
    cover_url: str = ""            # 封面图地址（文章页 og:image 或调用方 hint）
    cover_path: Path | None = None  # 封面图本地路径（导出时下载后填入）


# ---------------------------------------------------------------------- 抓取
def fetch_html(url: str, cookies: list[dict] | None = None) -> str:
    """抓取文章页 HTML（通道 A 内部使用；通道 B 请优先用 ArticleFetcher）。

    增强请求头与可选 cookies，降低触发反爬概率。
    """
    headers = {
        "User-Agent": UA,
        "Referer": "https://mp.weixin.qq.com/",
        "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
                   "image/avif,image/webp,*/*;q=0.8"),
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    s = requests.Session()
    for c in cookies or []:
        s.cookies.set(c.get("name"), c.get("value"),
                      domain=c.get("domain", ".qq.com"))
    resp = s.get(url, headers=headers, timeout=30)
    resp.raise_for_status()
    if not resp.encoding or resp.encoding.lower() in ("iso-8859-1",):
        resp.encoding = resp.apparent_encoding or "utf-8"
    return resp.text


def download_image(url: str) -> Path | None:
    """下载图片到缓存目录，返回本地路径；失败返回 None。

    第 4 周起走内容哈希存储（见 images.store_image）：同一 URL 不重复
    下载，不同 URL 但内容相同的图片也只存一份。
    """
    return store_image(url)


# ---------------------------------------------------------------------- 解析
def _collect_inline(tag: Tag, runs: list[Run], bold=False, italic=False,
                    underline=False) -> None:
    """递归收集行内节点，累积粗体/斜体/下划线样式。"""
    for child in tag.children:
        if isinstance(child, NavigableString):
            text = str(child)
            if text.strip("\n"):
                runs.append(Run(text, bold, italic, underline))
        elif isinstance(child, Tag):
            if child.name == "br":
                runs.append(Run("\n", bold, italic, underline))
                continue
            if child.name == "img":
                continue  # 图片在块级处理
            _collect_inline(
                child, runs,
                bold=bold or child.name in INLINE_BOLD,
                italic=italic or child.name in INLINE_ITALIC,
                underline=underline or child.name == "u",
            )


def _walk(tag: Tag, blocks: list[Block]) -> None:
    """深度优先遍历内容树，产出块级 Block。"""
    has_block_child = any(
        isinstance(c, Tag) and (c.name in BLOCK_TAGS or c.find(BLOCK_TAGS))
        for c in tag.children
    )
    if tag.name == "img":
        src = tag.get("data-src") or tag.get("src")
        if src:
            img = download_image(src)
            if img:
                blocks.append(Block(type="image", image_path=img))
        return

    if tag.name in BLOCK_TAGS and not has_block_child:
        # 叶子块：图片 + 文字
        for img in tag.find_all("img"):
            src = img.get("data-src") or img.get("src")
            if src:
                local = download_image(src)
                if local:
                    blocks.append(Block(type="image", image_path=local))
        runs: list[Run] = []
        _collect_inline(tag, runs)
        text = "".join(r.text for r in runs).strip()
        if not text:
            return
        if tag.name.startswith("h"):
            blocks.append(Block(type="heading", runs=runs, level=int(tag.name[1])))
        elif tag.name == "blockquote":
            blocks.append(Block(type="quote", runs=runs))
        elif tag.name == "li":
            blocks.append(Block(type="list_item", runs=runs))
        else:
            blocks.append(Block(type="paragraph", runs=runs))
        return

    # 容器节点：继续下钻
    for child in tag.children:
        if isinstance(child, Tag):
            if child.name == "img":
                src = child.get("data-src") or child.get("src")
                if src:
                    local = download_image(src)
                    if local:
                        blocks.append(Block(type="image", image_path=local))
            elif child.find(["img"] + list(BLOCK_TAGS)) or child.name in BLOCK_TAGS:
                _walk(child, blocks)
            else:
                runs = []
                _collect_inline(child, runs)
                text = "".join(r.text for r in runs).strip()
                if text:
                    blocks.append(Block(type="paragraph", runs=runs))
        elif isinstance(child, NavigableString) and str(child).strip():
            blocks.append(Block(type="paragraph", runs=[Run(str(child).strip())]))


def parse_article(html: str, url: str = "", title_hint: str = "",
                  publish_time_hint: int | None = None,
                  digest_hint: str = "", cover_url_hint: str = "") -> Article:
    """解析文章 HTML 为结构化 Article。

    封面地址优先取页面 `og:image`，没有时用调用方给的 cover_url_hint
    （如上游元数据里带封面地址）；两者都没有则 cover_url 为空，
    导出时跳过封面、不报错。
    """
    soup = BeautifulSoup(html, "lxml")

    # 标题
    title = (soup.select_one("#activity-name")
             or soup.select_one("h1.rich_media_title")
             or soup.select_one("h1"))
    title_text = title.get_text(strip=True) if title else title_hint or "无标题"

    # 封面：og:image
    cover_url = ""
    og_image = soup.select_one('meta[property="og:image"]')
    if og_image and og_image.get("content"):
        cover_url = str(og_image["content"]).strip()
    if not cover_url:
        cover_url = (cover_url_hint or "").strip()

    # 发布时间：优先页面内时间，其次 API 的 create_time
    publish_time = ""
    t = soup.select_one("#publish_time")
    if t:
        publish_time = t.get_text(strip=True)
    if not publish_time and publish_time_hint:
        publish_time = datetime.fromtimestamp(publish_time_hint).strftime(
            "%Y-%m-%d %H:%M")

    # 正文容器
    content = soup.select_one("#js_content") or soup.select_one(".rich_media_content")
    if content is None:
        raise ParseError(f"未找到正文容器 #js_content：{url}")

    # 清洗：去掉脚本/样式/隐藏节点
    for bad in content.find_all(["script", "style", "svg"]):
        bad.decompose()

    blocks: list[Block] = []
    _walk(content, blocks)
    logger.info("文章《%s》解析完成：%s 个内容块", title_text, len(blocks))

    return Article(
        title=title_text,
        publish_time=publish_time,
        url=url,
        digest=digest_hint,
        blocks=blocks,
        cover_url=cover_url,
    )
