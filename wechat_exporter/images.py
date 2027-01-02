"""第 4 周：图片本地化去重与封面图。

图片去重（正文图片）：
  - 同一篇文章内或跨文章重复的图片只存一份：先按规范化 URL
    （去 fragment）做运行内缓存，同一 URL 不重复下载；再按下载到的
    字节内容算 SHA-256，不同 URL 但内容相同的图片也只存一份。
  - 存储位置沿用原来的图片缓存目录（`settings.image_cache_dir`，
    默认 `.image_cache/`），文件名改为内容哈希
    `<sha256>.<ext>`（原来是 URL 的 MD5，同一内容不同 URL 会存多份）。
  - 去重命中的情况记入运行内列表 `dedup_hits`，导出结束由 pipeline
    统一写到 `output/images.log`（见 `flush_image_dedup_log`）。

封面图：
  - 文章页的 `og:image`（或调用方给的 cover_url_hint）是封面地址；
    导出时下载到输出目录下的统一 `covers/` 目录，文件名同样按
    内容哈希命名，同一封面多篇文章共用只存一份。
  - docx / pdf / md 各自引用该封面文件；无封面或下载失败时不报错，
    只记一条 warning，导出照常进行。
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

import requests

from .config import settings

logger = logging.getLogger("dwechatword.images")

COVERS_DIRNAME = "covers"
IMAGES_LOG_FILENAME = "images.log"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

_EXT_BY_MIME = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
}


@dataclass
class ImageDedupRecord:
    """一次图片去重命中：url 的图片已存过，复用了已有文件。"""
    url: str
    stored_path: str      # 复用的本地文件（相对缓存目录的文件名）
    first_url: str        # 第一次存下这份内容的图片 URL
    reason: str           # same_url：同一 URL；same_content：不同 URL 但内容相同


# 运行内状态：URL → 已存路径；内容哈希 → 首次出现的 URL；去重命中记录。
_url_cache: dict[str, Path] = {}
_hash_first_url: dict[str, str] = {}
dedup_hits: list[ImageDedupRecord] = []


def normalize_image_url(url: str) -> str:
    """图片 URL 规范化：去首尾空白与 fragment（# 后的部分不影响内容）。"""
    url = (url or "").strip()
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.netloc, parts.path,
                           parts.query, ""))
    except ValueError:
        return url


def _ext_for(content_type: str, url: str) -> str:
    """按响应 Content-Type 定扩展名，取不到时退到 URL 里的 wx_fmt，再退 .jpg。"""
    mime = (content_type or "").split(";")[0].strip().lower()
    if mime in _EXT_BY_MIME:
        return _EXT_BY_MIME[mime]
    m = re.search(r"wx_fmt=(\w+)", url)
    if m:
        return "." + m.group(1).lower()
    return ".jpg"


def _default_fetch(url: str) -> tuple[bytes, str]:
    """默认下载器：返回（字节内容，Content-Type）。"""
    resp = requests.get(url, headers={"User-Agent": UA}, timeout=20)
    resp.raise_for_status()
    return resp.content, resp.headers.get("Content-Type", "")


def store_image(url: str, dest_dir: Path | None = None,
                fetcher: Callable[[str], tuple[bytes, str]] | None = None
                ) -> Path | None:
    """下载一张图片并按内容哈希存入 dest_dir，返回本地路径；失败返回 None。

    同一 URL 第二次出现直接返回已存路径（same_url）；不同 URL 但
    内容哈希相同也只存一份（same_content），两次命中都记入 dedup_hits。
    fetcher 可注入（测试用），默认走 requests；不联网的调用方
    （如离线测试）应传自己的 fetcher。
    """
    if not url or not url.startswith("http"):
        return None
    dest_dir = dest_dir or settings.image_cache_dir
    dest_dir.mkdir(parents=True, exist_ok=True)

    norm_url = normalize_image_url(url)
    cached = _url_cache.get(norm_url)
    if cached is not None and cached.exists():
        dedup_hits.append(ImageDedupRecord(
            url=url, stored_path=cached.name,
            first_url=_hash_first_url.get(_hash_of_path(cached), url),
            reason="same_url"))
        return cached

    fetch = fetcher or _default_fetch
    try:
        content, content_type = fetch(url)
    except Exception as e:  # noqa: BLE001 单图失败不影响整体导出
        logger.warning("图片下载失败 %s: %s", url, e)
        return None
    if not content:
        logger.warning("图片下载为空 %s", url)
        return None

    digest = hashlib.sha256(content).hexdigest()
    path = dest_dir / f"{digest}{_ext_for(content_type, url)}"
    if path.exists():
        first_url = _hash_first_url.get(digest, url)
        dedup_hits.append(ImageDedupRecord(
            url=url, stored_path=path.name, first_url=first_url,
            reason="same_content"))
    else:
        try:
            path.write_bytes(content)
        except OSError as e:
            logger.warning("图片写入失败 %s: %s", path, e)
            return None
        _hash_first_url.setdefault(digest, url)
    _url_cache[norm_url] = path
    return path


def _hash_of_path(path: Path) -> str:
    """从内容哈希命名的文件名取回哈希（供 same_url 命中找 first_url 用）。"""
    return path.stem


def reset_image_store() -> None:
    """清空运行内图片缓存与去重记录（测试用；正常导出一轮共用一份）。"""
    _url_cache.clear()
    _hash_first_url.clear()
    dedup_hits.clear()


def write_image_dedup_log(hits: list[ImageDedupRecord], log_path: Path) -> Path:
    """把去重命中追加写入 images.log（不存在则新建），一行一条。"""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for h in hits:
        reason = ("同一 URL" if h.reason == "same_url"
                  else "不同 URL 但内容相同")
        lines.append(
            f"[图片去重] {reason}：{h.url} → 已存 {h.stored_path}"
            f"（首次来源：{h.first_url}）")
    with log_path.open("a", encoding="utf-8") as f:
        f.write("\n".join(lines) + ("\n" if lines else ""))
    return log_path


def flush_image_dedup_log(out_dir: Path | None = None) -> int:
    """导出结束时把本轮图片去重命中写入 `output/images.log` 并清空列表。

    返回写入的条数（0 条时不建文件）。
    """
    if not dedup_hits:
        return 0
    out_dir = out_dir or settings.output_dir
    hits = list(dedup_hits)
    dedup_hits.clear()
    write_image_dedup_log(hits, out_dir / IMAGES_LOG_FILENAME)
    logger.info("图片去重 %s 处，详情见 %s",
                len(hits), out_dir / IMAGES_LOG_FILENAME)
    return len(hits)


def fetch_cover(url: str, covers_dir: Path,
                downloader: Callable[[str], tuple[bytes, str]] | None = None
                ) -> Path | None:
    """下载文章封面图到统一 covers 目录，返回本地路径。

    文件名按内容哈希命名，同一封面多篇文章共用只存一份；
    无 URL 或下载失败返回 None（调用方不报错，照常导出正文）。
    """
    if not url:
        return None
    path = store_image(url, dest_dir=covers_dir, fetcher=downloader)
    if path is None:
        logger.warning("封面图下载失败，已跳过封面：%s", url)
    return path
