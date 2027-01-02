"""多通道去重合并（第 3 周）：同一篇文章可能在三个通道都出现过。

统一标识（按优先级）：
  1. 链接：规范化后去重。规范化规则：统一 http/https、域名小写、
     去掉 fragment、去掉尾部斜杠、去掉 tracking 参数（scene/srcid/
     utm_* 等）、剩余参数排序；微信文章页链接 `mp.weixin.qq.com/s/<id>`
     以路径上的 id 为准，query 全去掉（id 本身已唯一标识一篇文章）。
  2. 标题 + 首次发表时间：二次判定，只用于链接缺失的记录（保守策略，
     避免把标题相同但内容不同的文章误合并——例如同日同名连载）。
     两条记录标题规范化后相同、且首次发表时间落在同一天，才算重复。

合并结果：保留首次发表时间最早的那份记录（时间未知视为最晚），
合并来源通道列表（如 api+official），被去掉的重复项记入去重日志，
不删除任何本地文件。

本模块只依赖标准库，不联网、不读 .env、不碰凭证。
"""

from __future__ import annotations

import csv
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

logger = logging.getLogger("dwechatword.dedup")

# 链接里只起追踪/分享作用的参数，去重时一律去掉。注意 __biz/mid/idx/sn
# 不在这里：/s?__biz=...&mid=...&idx=...&sn=... 形式的链接靠它们标识文章。
TRACKING_PARAMS = {
    "scene", "srcid", "from", "uin", "key", "pass_ticket", "timestamp",
    "ver", "signature", "devicetype", "version", "nettype", "lang",
    "exportkey", "openid", "token", "f", "ajax", "mpshare", "click",
    "sharer_shareid", "sharer_sharetime", "share_source", "share_source_id",
    "share_source_id", "from_source", "fromshare", "isappinstalled",
    "wx_header", "new", "ascene", "subscene", "sessionid", "clicktime",
}

# 微信文章页路径：/s/<id>，id 唯一标识一篇文章
_WEIXIN_ARTICLE_PATH = re.compile(r"^/s/[^/]+$")

INDEX_FILENAME = "index.csv"
DEDUP_LOG_FILENAME = "dedup.log"


# ------------------------------------------------------------------ 规范化
def normalize_link(link: str) -> str:
    """把文章链接规范化为去重用的标准形式（不带协议头）。

    空链接返回 ""。同篇文章在不同通道/不同分享场景下的链接
    （http 与 https、带 tracking 参数、末尾斜杠）规范化后相同。
    """
    link = (link or "").strip()
    if not link:
        return ""
    # 无协议头的裸链接（如状态文件里已规范化过的 key）先补一个协议头再解析
    if "://" not in link:
        link = "https://" + link
    try:
        parts = urlsplit(link)
    except ValueError:
        return link.strip().lower()
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = parts.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    # 微信文章页：路径上的 id 就是文章本身，query 全是追踪/分享参数
    if host in {"mp.weixin.qq.com", "weixin.qq.com"} \
            and _WEIXIN_ARTICLE_PATH.match(path):
        return f"{host}{path}"
    # 其他链接：去掉 tracking 参数，剩余参数按名字排序
    kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if k.lower() not in TRACKING_PARAMS
            and not k.lower().startswith("utm_")]
    kept.sort()
    query = "&".join(f"{k}={v}" for k, v in kept)
    return f"{host}{path}" + (f"?{query}" if query else "")


def normalize_title(title: str) -> str:
    """标题规范化：去首尾空白、折叠空白（含全角空格）、小写折叠。"""
    text = (title or "").replace("\u3000", " ")
    return re.sub(r"\s+", " ", text).strip().casefold()


def _create_day(meta: dict[str, Any]) -> str:
    """首次发表时间所在的日期（UTC，YYYY-MM-DD）；取不到返回 ""。"""
    try:
        ts = int(meta.get("create_time") or 0)
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def article_key(meta: dict[str, Any]) -> str:
    """文章在状态文件 / 索引里的唯一键：规范化链接；无链接时退到 media_id+标题。

    与 sync_state.article_key 是同一个函数（定义于此，避免循环引用，
    sync_state 从这里导入后重新导出）。
    """
    link = normalize_link(meta.get("link") or "")
    if link:
        return link
    media_id = meta.get("media_id", "")
    return f"material:{media_id}:{meta.get('title', '')}"


def article_fingerprint(meta: dict[str, Any]) -> str:
    """文章指纹：优先规范化链接；无链接时退到标题+首次发表日期。"""
    link = normalize_link(meta.get("link", ""))
    if link:
        return f"link:{link}"
    title = normalize_title(meta.get("title", ""))
    day = _create_day(meta)
    if title and day:
        return f"title_time:{title}|{day}"
    return ""


# ------------------------------------------------------------------ 合并
@dataclass
class DuplicateRecord:
    """一条被去重掉的重复记录（记入去重日志，不删除文件）。"""
    title: str
    link: str
    channel: str
    reason: str  # same_link：链接相同；same_title_time：标题+首次发表时间相同
    kept_title: str
    kept_link: str
    dropped_key: str = ""  # 被去重掉的记录在状态文件里的 key
    kept_key: str = ""     # 保留的记录在状态文件里的 key


@dataclass
class MergeResult:
    """多通道合并结果。"""
    merged: list[dict[str, Any]] = field(default_factory=list)
    duplicates: list[DuplicateRecord] = field(default_factory=list)
    filled_count: int = 0  # 仅由非首个通道补进来的篇数（补漏）


def _create_time(meta: dict[str, Any]) -> int:
    try:
        return int(meta.get("create_time") or 0)
    except (TypeError, ValueError):
        return 0


def _update_time(meta: dict[str, Any]) -> int:
    try:
        return int(meta.get("update_time") or meta.get("create_time") or 0)
    except (TypeError, ValueError):
        return 0


def _prefer_keeper(current: dict[str, Any], incoming: dict[str, Any]) -> bool:
    """incoming 是否应取代 current 成为保留的那份记录。

    优先保留首次发表时间最早的；时间相同或未知时，优先保留正文、
    media_id 更完整的那份；再相同则保留先到的。
    """
    cur_t, inc_t = _create_time(current), _create_time(incoming)
    if inc_t and (not cur_t or inc_t < cur_t):
        return True
    if cur_t and (not inc_t or inc_t > cur_t):
        return False
    # 时间相同：链接 > 正文 / media_id 更完整的胜出（链接是首要标识，
    # 无链接的记录当 keeper 会丢掉文章 URL）
    cur_score = (2 * bool(normalize_link(current.get("link", "")))
                 + bool(current.get("content_html"))
                 + bool(current.get("media_id")))
    inc_score = (2 * bool(normalize_link(incoming.get("link", "")))
                 + bool(incoming.get("content_html"))
                 + bool(incoming.get("media_id")))
    return inc_score > cur_score


def _same_title_time(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """二次判定：标题相同且首次发表时间在同一天，且至少一方没有链接。

    链接都存在但规范化后不同时，不按标题合并——那很可能是标题相同
    但内容不同的两篇文章。
    """
    title_a, title_b = normalize_title(a.get("title", "")), normalize_title(b.get("title", ""))
    if not title_a or title_a != title_b:
        return False
    day_a, day_b = _create_day(a), _create_day(b)
    if not day_a or day_a != day_b:
        return False
    return not normalize_link(a.get("link", "")) or not normalize_link(b.get("link", ""))


def merge_channels(*channel_lists: tuple[str, list[dict[str, Any]]]) -> MergeResult:
    """多通道去重合并入口：把各通道的文章列表合成一份。

    参数：(通道名, 文章元数据列表) 的元组，第一个通道视为主通道，
    其余通道只起补漏作用。返回合并后的文章列表（每篇带 channels 字段，
    如 ["api", "official"]）、被去重的重复项，以及仅由补漏通道
    补进来的篇数 filled_count。

    api 通道需要扫码登录：调用方把已经取到的 api 列表传进来即可，
    本函数不做任何登录或网络请求。
    """
    merged: list[dict[str, Any]] = []
    by_link: dict[str, dict[str, Any]] = {}
    duplicates: list[DuplicateRecord] = []
    primary_channel = channel_lists[0][0] if channel_lists else ""

    def _add_to(keeper: dict[str, Any], incoming: dict[str, Any],
                channel: str) -> None:
        """把 incoming 的信息合并进 keeper（通道、media_id、时间、正文）。

        通道取双方 channels 列表的并集；keeper 为空的字段（链接、
        media_id、正文、摘要、标题等）用 incoming 的补齐；首次发表时间
        取较早的，更新时间取较晚的。
        """
        channels = keeper.setdefault("channels", [])
        for c in list(incoming.get("channels") or []) + ([channel] if channel else []):
            if c and c not in channels:
                channels.append(c)
        for field_name in ("link", "media_id", "content_html", "digest",
                           "title", "author", "thumb_media_id"):
            if not keeper.get(field_name) and incoming.get(field_name):
                keeper[field_name] = incoming[field_name]
        keeper["create_time"] = min(
            [t for t in (_create_time(keeper), _create_time(incoming)) if t]
            or [0])
        keeper["update_time"] = max(_update_time(keeper), _update_time(incoming))

    for channel, metas in channel_lists:
        for meta in metas:
            record = dict(meta)
            link_key = normalize_link(record.get("link", ""))
            keeper = by_link.get(link_key) if link_key else None
            reason = "same_link" if keeper else ""
            if keeper is None:
                # 二次判定：标题 + 首次发表时间（仅链接缺失时）
                for candidate in merged:
                    if _same_title_time(candidate, record):
                        keeper = candidate
                        reason = "same_title_time"
                        break
            if keeper is None:
                record.setdefault("channels", [channel] if channel else [])
                merged.append(record)
                if link_key:
                    by_link[link_key] = record
                continue
            # 已有重复：决定保留哪一份，另一份记入去重日志
            if _prefer_keeper(keeper, record):
                dropped, kept = keeper, record
                idx = merged.index(keeper)
                # _add_to 会把双方 channels 并集、空字段互补
                _add_to(kept, dropped, channel)
                if link_key:
                    by_link[link_key] = kept
                merged[idx] = kept
            else:
                dropped, kept = record, keeper
                _add_to(kept, dropped, channel)
                # 被去重掉的那份若有自己的链接，也指向 keeper，
                # 后续再出现同一链接的副本时仍能合并到同一篇
                if link_key:
                    by_link[link_key] = kept
            duplicates.append(DuplicateRecord(
                title=str(dropped.get("title", "")),
                link=str(dropped.get("link", "")),
                channel=channel, reason=reason,
                kept_title=str(kept.get("title", "")),
                kept_link=str(kept.get("link", "")),
                dropped_key=article_key(dropped),
                kept_key=article_key(kept),
            ))

    filled = (sum(1 for m in merged
                   if primary_channel not in (m.get("channels") or []))
              if primary_channel else 0)
    if duplicates:
        logger.info("多通道去重：共 %s 篇，去重 %s 篇，合并后 %s 篇",
                    sum(len(m) for _, m in channel_lists),
                    len(duplicates), len(merged))
    return MergeResult(merged=merged, duplicates=duplicates, filled_count=filled)


def fill_gaps(primary: tuple[str, list[dict[str, Any]]],
              *fallbacks: tuple[str, list[dict[str, Any]]]) -> MergeResult:
    """补漏入口：主通道列不出的文章，用其他通道的列表补齐。

    例如 official（素材接口）列不出的群发历史文章，用 api 通道的
    列表补齐。filled_count 即补进来的篇数。
    """
    return merge_channels(primary, *fallbacks)


# ------------------------------------------------------------------ 索引与日志
# 第 4 周起追加四列：封面文件、docx 文件、pdf 文件、归档月份。
# 前八列与排序（首次发表时间升序）保持第 3 周不变。
INDEX_COLUMNS = ["首次发表时间", "标题", "链接", "来源通道", "media_id",
                 "更新时间", "本地文件", "状态",
                 "封面文件", "docx 文件", "pdf 文件", "归档月份"]


def _fmt_time(ts: int) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _archive_month_from_files(file_list: list[str]) -> str:
    """从本地文件路径取归档月份：文件在 `YYYY-MM/` 子目录下时取其首段；
    取不到返回 ""（调用方再退到首次发表时间）。"""
    for f in file_list:
        first = f.replace("\\", "/").split("/", 1)[0] if "/" in f else ""
        if re.fullmatch(r"\d{4}-\d{2}", first or ""):
            return first
    return ""


def write_index(metas: list[dict[str, Any]], index_path: Path,
                state: Any = None) -> Path:
    """写统一索引 index.csv：一份完整的文章清单，含来源通道。

    metas 为合并后的文章列表（每篇带 channels）；state 为 SyncState
    实例（可选），用于填本地文件与状态列；同一篇文章在索引与
    状态文件里只出现一次（都以规范化链接为键）。

    第 4 周新增四列（封面文件、docx 文件、pdf 文件、归档月份）：
    文件路径取自状态条目（无状态时退到 meta 自身的 files / cover
    字段，如通道 article 的本次导出记录）；归档月份优先取文件
    实际所在的 `YYYY-MM/` 子目录，取不到时退到首次发表时间。
    前八列与按首次发表时间升序的排序保持第 3 周不变。
    """
    index_path.parent.mkdir(parents=True, exist_ok=True)
    rows = sorted(metas,
                  key=lambda m: (_create_time(m) or 0,
                                 normalize_title(m.get("title", ""))))
    with index_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(INDEX_COLUMNS)
        for meta in rows:
            key = article_key(meta)
            files, status, cover = "", "待导出", ""
            if state is not None:
                entry, failed = state.lookup(key)
                if entry:
                    files = ";".join(entry.get("files", []))
                    cover = entry.get("cover", "") or ""
                    status = "已导出"
                elif failed:
                    status = "导出失败"
            if not files:
                files = ";".join(meta.get("files") or [])
            if not cover:
                cover = meta.get("cover") or ""
            file_list = [x for x in files.split(";") if x]
            docx_file = next((x for x in file_list
                              if x.lower().endswith(".docx")), "")
            pdf_file = next((x for x in file_list
                             if x.lower().endswith(".pdf")), "")
            month = (_archive_month_from_files(file_list)
                     or meta.get("archive_month") or _create_day(meta)[:7])
            writer.writerow([
                _fmt_time(_create_time(meta)),
                meta.get("title", ""),
                meta.get("link", ""),
                "+".join(meta.get("channels") or []),
                meta.get("media_id", ""),
                _fmt_time(_update_time(meta)),
                files,
                status,
                cover,
                docx_file,
                pdf_file,
                month,
            ])
    logger.info("统一索引已写入 %s（共 %s 篇）", index_path, len(rows))
    return index_path


def write_dedup_log(duplicates: list[DuplicateRecord], log_path: Path) -> Path:
    """写去重日志 dedup.log：每条重复记录一行，说明去重原因与保留项。"""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for d in duplicates:
        reason = ("链接相同" if d.reason == "same_link"
                  else "标题+首次发表时间相同")
        lines.append(
            f"[{reason}] 去重《{d.title}》（{d.channel}，{d.link or '无链接'}）"
            f"→ 保留《{d.kept_title}》（{d.kept_link or '无链接'}）")
    log_path.write_text("\n".join(lines) + ("\n" if lines else ""),
                        encoding="utf-8")
    return log_path


def load_dedup_log(log_path: Path) -> list[str]:
    """读去重日志（不存在返回空列表）。"""
    try:
        return [line for line in log_path.read_text(encoding="utf-8").splitlines()
                if line.strip()]
    except FileNotFoundError:
        return []


def load_index(index_path: Path) -> list[dict[str, str]]:
    """读统一索引 index.csv（不存在返回空列表）。"""
    try:
        with index_path.open(encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []
