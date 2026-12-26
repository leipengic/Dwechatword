"""增量同步状态：记录已导出文章，支持断点续跑与失败重试。

状态文件：`output/.sync_state.json`（OUTPUT_DIR 下，不入库）。
只用于按列表批量导出的通道（api / official）；通道 article 是按给定链接
逐篇直抓，调用方每次显式指定链接，不适用增量跳过。

结构：
    {"version": 1,
     "articles": {"<key>": {"title": ..., "update_time": ...,
                            "exported_at": ..., "files": [...]}},
     "failed":   {"<key>": {"title": ..., "error": ..., "failed_at": ...}}}

key 的取法：优先用文章链接（三个通道都有）；链接为空时用
`material:<media_id>:<标题>`（素材接口多图文共用一个 media_id 时区分各篇）。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import settings

logger = logging.getLogger("dwechatword.sync_state")

STATE_VERSION = 1
STATE_FILENAME = ".sync_state.json"


def article_key(meta: dict[str, Any]) -> str:
    """文章在状态文件里的唯一键。"""
    link = (meta.get("link") or "").strip()
    if link:
        return link
    media_id = meta.get("media_id", "")
    return f"material:{media_id}:{meta.get('title', '')}"


def article_time(meta: dict[str, Any]) -> int:
    """文章的更新时间戳（秒）；取不到返回 0，表示未知、每次都重导。"""
    try:
        return int(meta.get("update_time") or meta.get("create_time") or 0)
    except (TypeError, ValueError):
        return 0


class SyncState:
    """增量同步状态：每次成功导出后立即落盘，中断后下次运行可续跑。"""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or settings.output_dir / STATE_FILENAME
        self._data: dict[str, Any] = {"version": STATE_VERSION,
                                      "articles": {}, "failed": {}}
        self.load()

    # ------------------------------------------------------------------ 读写
    def load(self) -> None:
        try:
            raw = self.path.read_text(encoding="utf-8")
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("version") == STATE_VERSION:
                self._data = data
                self._data.setdefault("articles", {})
                self._data.setdefault("failed", {})
            else:
                logger.warning("同步状态文件格式不符，已按空状态处理：%s", self.path)
        except FileNotFoundError:
            pass  # 首次运行，尚无状态文件
        except (OSError, ValueError) as e:
            logger.warning("同步状态文件损坏，已按空状态处理：%s（%s）", self.path, e)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(self.path)  # 原子替换，避免写一半中断导致文件损坏

    # ------------------------------------------------------------------ 查询
    def is_up_to_date(self, key: str, update_time: int) -> bool:
        """该文章是否已导出且未更新：是则跳过。时间未知（0）时一律重导。"""
        if update_time <= 0:
            return False
        entry = self._data["articles"].get(key)
        return bool(entry) and int(entry.get("update_time", 0)) >= update_time

    def get_failed(self) -> dict[str, Any]:
        return dict(self._data["failed"])

    # ------------------------------------------------------------------ 更新
    def mark_exported(self, key: str, title: str, update_time: int,
                      files: list[str]) -> None:
        self._data["articles"][key] = {
            "title": title,
            "update_time": update_time,
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "files": files,
        }
        self._data["failed"].pop(key, None)
        self.save()

    def mark_failed(self, key: str, title: str, error: str) -> None:
        self._data["failed"][key] = {
            "title": title,
            "error": error,
            "failed_at": datetime.now(timezone.utc).isoformat(),
        }
        self.save()
