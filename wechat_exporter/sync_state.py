"""增量同步状态：记录已导出文章，支持断点续跑与失败重试。

状态文件：`output/.sync_state.json`（OUTPUT_DIR 下，不入库）。
只用于按列表批量导出的通道（api / official）；通道 article 是按给定链接
逐篇直抓，调用方每次显式指定链接，不适用增量跳过。

结构：
    {"version": 1,
     "articles": {"<key>": {"title": ..., "update_time": ...,
                            "exported_at": ..., "files": [...]}},
     "failed":   {"<key>": {"title": ..., "error": ..., "failed_at": ...}}}

key 的取法（第 3 周起统一为规范化链接，见 dedup.normalize_link）：
  优先用文章链接（三个通道都有），规范化后作为键——同一篇文章
  在不同通道的链接写法不同（http/https、tracking 参数）时也只记一份；
  链接为空时用 `material:<media_id>:<标题>`（素材接口多图文共用一个
  media_id 时区分各篇）。加载旧状态文件时会自动把旧 key（原始链接）
  迁移为规范化 key，重复的旧条目只保留更新时间较新的那份。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import settings
from .dedup import article_key, normalize_link

logger = logging.getLogger("dwechatword.sync_state")

STATE_VERSION = 1
STATE_FILENAME = ".sync_state.json"

# article_key 定义在 dedup.py（统一标识），这里重新导出，
# 老调用方 `from .sync_state import article_key` 不受影响。
__all__ = ["SyncState", "article_key", "article_time",
           "STATE_VERSION", "STATE_FILENAME"]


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
                self._migrate_keys()
            else:
                logger.warning("同步状态文件格式不符，已按空状态处理：%s", self.path)
        except FileNotFoundError:
            pass  # 首次运行，尚无状态文件
        except (OSError, ValueError) as e:
            logger.warning("同步状态文件损坏，已按空状态处理：%s（%s）", self.path, e)

    def _migrate_keys(self) -> None:
        """把旧 key（原始链接）迁移为规范化 key，同一篇文章只留一份。

        第 3 周之前状态文件用原始链接做 key；同一篇文章在不同通道
        写法不同时会留下多条旧记录。迁移时按规范化 key 合并，
        更新时间较新的那份胜出，多余的旧条目丢弃并记一条日志。
        """
        for section in ("articles", "failed"):
            entries = self._data.get(section, {})
            migrated: dict[str, Any] = {}
            dropped = 0
            for key, entry in entries.items():
                new_key = key
                if isinstance(key, str) and key.startswith(("http://", "https://")):
                    new_key = normalize_link(key)
                old = migrated.get(new_key)
                if old is None:
                    migrated[new_key] = entry
                    continue
                # 两条旧记录撞到同一个规范化 key：留更新时间较新的，
                # 但来源通道取并集（同一篇文章可能两个通道都导过）
                old_time = int(old.get("update_time") or 0)
                new_time = int(entry.get("update_time") or 0)
                winner, loser = (entry, old) if new_time > old_time else (old, entry)
                merged_channels = list(dict.fromkeys(
                    list(winner.get("channels") or [])
                    + list(loser.get("channels") or [])))
                winner["channels"] = merged_channels
                migrated[new_key] = winner
                dropped += 1
            if dropped:
                logger.info("同步状态迁移：%s 区合并 %s 条重复旧记录", section, dropped)
            self._data[section] = migrated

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

    def lookup(self, key: str) -> tuple[dict[str, Any] | None,
                                        dict[str, Any] | None]:
        """查一篇文章的状态条目与失败记录（供统一索引填本地文件/状态列）。"""
        return (self._data["articles"].get(key),
                self._data["failed"].get(key))

    def remove(self, key: str) -> None:
        """删除一篇文章的状态条目与失败记录（去重合并后清理重复 key 用）。"""
        self._data["articles"].pop(key, None)
        self._data["failed"].pop(key, None)
        self.save()

    def set_channels(self, key: str, channels: list[str]) -> None:
        """补写一篇文章的来源通道（去重合并后，索引与状态保持一致）。"""
        entry = self._data["articles"].get(key)
        if entry is not None:
            entry["channels"] = list(channels)
            self.save()

    def entries_as_metas(self) -> list[dict[str, Any]]:
        """把状态文件里的全部文章还原为元数据列表（dedupe 命令合并用）。

        key 是规范化链接，还原时补回 https:// 协议头；material: 开头的
        key 还原出 media_id。channels 字段取条目里存的来源通道，
        老条目没有该字段时为空列表。
        """
        metas: list[dict[str, Any]] = []
        for key, entry in self._data["articles"].items():
            meta = self._entry_to_meta(key, entry)
            if meta is not None:
                metas.append(meta)
        for key, entry in self._data["failed"].items():
            meta = self._entry_to_meta(key, entry)
            if meta is not None:
                metas.append(meta)
        return metas

    @staticmethod
    def _entry_to_meta(key: str, entry: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(entry, dict):
            return None
        if key.startswith("material:"):
            parts = key.split(":", 2)
            return {"link": "", "media_id": parts[1] if len(parts) > 1 else "",
                    "title": entry.get("title", ""),
                    "create_time": int(entry.get("update_time") or 0),
                    "update_time": int(entry.get("update_time") or 0),
                    "channels": list(entry.get("channels") or [])}
        return {"link": f"https://{key}",
                "title": entry.get("title", ""),
                "create_time": int(entry.get("update_time") or 0),
                "update_time": int(entry.get("update_time") or 0),
                "channels": list(entry.get("channels") or [])}

    # ------------------------------------------------------------------ 更新
    def mark_exported(self, key: str, title: str, update_time: int,
                      files: list[str],
                      channels: list[str] | None = None,
                      cover: str | None = None) -> None:
        """记一篇文章已导出。files 为相对输出根目录的路径列表
        （第 4 周起含按月归档子目录，如 `2023-11/2023-11-15-标题.docx`）；
        cover 为封面文件相对路径（有才记，如 `covers/<哈希>.jpg`）。"""
        self._data["articles"][key] = {
            "title": title,
            "update_time": update_time,
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "files": files,
            "channels": list(channels or []),
        }
        if cover:
            self._data["articles"][key]["cover"] = cover
        self._data["failed"].pop(key, None)
        self.save()

    def mark_failed(self, key: str, title: str, error: str) -> None:
        self._data["failed"][key] = {
            "title": title,
            "error": error,
            "failed_at": datetime.now(timezone.utc).isoformat(),
        }
        self.save()
