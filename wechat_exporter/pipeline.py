"""流水线编排：三通道抓取 → 解析 → 多格式导出（Word / PDF / Markdown）。

通道：
  - "api"：后台接口批量导出（需扫码登录，仅本人公众号，按全部/时间范围）。
  - "article"：文章页直抓（无需登录，从链接列表逐篇抓取，绕过后台接口频控）。
  - "official"：官方 API 批量导出（AppID + AppSecret，个人订阅号走素材接口）。

导出：
  由 settings.export_formats 决定，支持 word / pdf / md 任意组合，
  统一复用 parser 产出的 Article/Block 结构。
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import settings
from .dedup import (DEDUP_LOG_FILENAME, INDEX_FILENAME, MergeResult,
                    fill_gaps, merge_channels, write_dedup_log, write_index)
from .docx_writer import build_docx
from .exceptions import OfficialAPIError, SessionExpiredError
from .fetcher import WeChatMPClient, collect_all_articles
from .images import COVERS_DIRNAME, fetch_cover, flush_image_dedup_log
from .login import get_session
from .material_fetcher import collect_material_articles
from .naming import archive_month, filename_run
from .official_client import OfficialClient
from .parser import Article, fetch_html, parse_article
from .article_fetcher import build_fetcher_from_session
from .sync_state import SyncState, article_key, article_time

logger = logging.getLogger("dwechatword.pipeline")


# ------------------------------------------------------------------ 导出分发
def _rel_path(path: Path) -> str:
    """文件路径转相对输出根目录的 posix 路径（如 `2023-11/2023-11-15-标题.docx`）；
    不在输出目录下时退回文件名（测试用的假路径走这条路）。"""
    try:
        return path.relative_to(settings.output_dir).as_posix()
    except ValueError:
        return path.name


def export_article(article: Article, out_dir: Path | None = None) -> list[Path]:
    """按配置的导出格式，把单篇 Article 渲染为文件，返回路径列表。

    第 4 周：先下载封面图（有 cover_url 时，存到输出目录下的 covers/，
    失败不报错、不中断正文导出），再按格式渲染；同名序号由调用方
    的 filename_run() 上下文统一分配（通道入口已包好）。
    """
    out_dir = out_dir or settings.output_dir
    if getattr(article, "cover_url", "") and not getattr(article, "cover_path", None):
        article.cover_path = fetch_cover(article.cover_url,
                                         out_dir / COVERS_DIRNAME)
    paths: list[Path] = []
    for fmt in settings.export_formats_list:
        if fmt == "word":
            paths.append(build_docx(article, out_dir=out_dir))
        elif fmt == "md":
            from .markdown_writer import build_markdown
            paths.append(build_markdown(article, out_dir=out_dir))
        elif fmt == "pdf":
            from .pdf_writer import build_pdf
            paths.append(build_pdf(article, out_dir=out_dir))
    return paths


# ------------------------------------------------------------------ 通道 A
def _run_api_channel(force: bool = False) -> list[Path]:
    """后台接口批量导出。"""
    session = get_session(auto_login=True)
    client = WeChatMPClient(session["token"], session["cookies"])

    try:
        fakeid = client.get_fakeid(settings.account_name)
    except SessionExpiredError:
        logger.warning("登录态失效，请重新扫码")
        raise
    logger.info("公众号 fakeid：%s", fakeid)

    time.sleep(random.uniform(5, 10))  # searchbiz 后冷却，降低频控概率

    articles = collect_all_articles(client, fakeid)
    logger.info("文章列表采集完成，共 %s 篇", len(articles))
    if not articles:
        return []

    # 第 3 周：同一篇文章在多个通道出现时只留一份；统一索引随导出更新
    merged = merge_channels(("api", articles))
    state = SyncState()
    _write_index(merged.merged, state)
    _log_duplicates(merged)

    def _to_article(meta: dict[str, Any]) -> Article:
        url = meta.get("link", "")
        html = fetch_html(url)
        return parse_article(
            html, url=url, title_hint=meta.get("title", ""),
            publish_time_hint=meta.get("create_time"),
            digest_hint=meta.get("digest", ""),
            cover_url_hint=meta.get("cover_url", ""),
        )

    # 第 4 周：同名序号在一次导出运行内统一分配
    with filename_run():
        exported, failed, skipped = _export_metas(merged.merged, state, force,
                                                   _to_article)
    _write_index(merged.merged, state)  # 导出后重写索引，补上本地文件与状态
    _summarize(exported, failed, skipped)
    return exported


# ------------------------------------------------------------------ 通道 B
def _run_article_channel(urls: list[str]) -> list[Path]:
    """文章页直抓导出（无需登录）。"""
    if not urls:
        logger.error("通道 article 需要提供文章链接列表（--urls 或 --urls-file）")
        return []

    # 第 3 周：先对链接列表去重（同一篇文章给多次链接也只抓一次）
    merged = merge_channels(("article", [{"link": u} for u in urls]))
    urls = [m["link"] for m in merged.merged]
    _log_duplicates(merged)

    # 若有登录态，复用其 cookies 增强请求可信度（可选）
    session = None
    try:
        session = get_session(auto_login=False)
    except SessionExpiredError:
        session = None
    fetcher = build_fetcher_from_session(session)

    exported: list[Path] = []
    failed: list[str] = []
    index_metas: list[dict[str, Any]] = []
    # 第 4 周：同名序号在一次导出运行内统一分配
    with filename_run():
        for i, url in enumerate(urls, 1):
            logger.info("[%s/%s] 直抓文章：%s", i, len(urls), url)
            try:
                html = fetcher.fetch_article(url)
                article = parse_article(html, url=url)
                paths = export_article(article)
                exported.extend(paths)
                index_metas.append({
                    "title": article.title,
                    "link": url,
                    "create_time": _parse_publish_time(article.publish_time),
                    "update_time": _parse_publish_time(article.publish_time),
                    "channels": ["article"],
                    # 第 4 周：索引新列的来源（相对输出根目录的路径）
                    "files": [_rel_path(p) for p in paths],
                    "cover": (_rel_path(article.cover_path)
                              if getattr(article, "cover_path", None) else ""),
                    "archive_month": archive_month(article.publish_time),
                })
            except Exception as e:  # noqa: BLE001 单篇失败不中断整体
                logger.error("文章直抓失败：%s（%s）", url, e)
                failed.append(url)
            if i < len(urls):
                time.sleep(settings.article_interval + random.uniform(0, 2))

    # 直抓通道不走增量状态，索引按本次抓到的文章写（失败的只记标题缺失行）
    _write_index(index_metas)
    _summarize(exported, failed)
    return exported


def _parse_publish_time(text: str) -> int:
    """把解析出的发布时间字符串（YYYY-MM-DD HH:MM）转时间戳；解析失败为 0。"""
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(text, fmt).timestamp())
        except (ValueError, TypeError):
            continue
    return 0


# ------------------------------------------------------------------ 通道 C
def _run_official_channel(force: bool = False,
                           api_articles: list[dict[str, Any]] | None = None
                           ) -> list[Path]:
    """官方 API 批量导出（个人订阅号走素材接口）。

    流程：能力探测（get_materialcount）→ 分页拉素材列表 → 正文 HTML
    直接解析导出。个人号调不通素材接口（48001）时给出明确原因与回退建议，
    不静默切换通道（切换到通道 api 需要扫码登录，不应在后台悄悄发生）。

    api_articles：调用方已取到的通道 A 文章列表（需扫码登录取得，
    本函数不主动登录）。传了就做补漏合并：素材接口列不出的群发历史文章
    用通道 A 的列表补齐；不传则只导出素材接口列出的文章。
    """
    if not settings.mp_appid or not settings.mp_appsecret:
        raise OfficialAPIError(
            40013, "未配置 MP_APPID / MP_APPSECRET，"
            "请复制 .env.example 为 .env 并填写（公众号后台 → 设置与开发 → 基本配置）；"
            "调用方 IP 也需加进该页的 IP 白名单，否则报 61004")

    client = OfficialClient(settings.mp_appid, settings.mp_appsecret)

    # 能力探测：先确认这个号能不能调素材接口
    try:
        counts = client.get_materialcount()
    except OfficialAPIError as e:
        if e.errcode == 48001:
            raise OfficialAPIError(
                48001, "该账号无法调用素材接口（48001）：个人订阅号权限可能已被回收，"
                "请改用通道 api（python main.py export，先扫码登录）") from e
        raise
    logger.info("素材库统计：图文 %s 篇，图片 %s 张",
                counts["news_count"], counts["image_count"])

    articles = collect_material_articles(client)
    logger.info("素材列表采集完成，共 %s 篇", len(articles))
    if not articles and not api_articles:
        return []

    # 第 3 周：多通道去重合并；传了 api 列表时做补漏（素材接口列不出的
    # 群发历史文章用通道 A 补齐），同一篇文章只留一份
    if api_articles:
        merged = fill_gaps(("official", articles), ("api", api_articles))
        if merged.filled_count:
            logger.info("补漏：通道 api 补齐 %s 篇素材接口未列出的文章",
                        merged.filled_count)
    else:
        merged = merge_channels(("official", articles))
    state = SyncState()
    _write_index(merged.merged, state)
    _log_duplicates(merged)

    def _to_article(meta: dict[str, Any]) -> Article:
        # 素材接口给的 content 就是正文 HTML，套一层 #js_content 复用解析器；
        # 从通道 api 补漏进来的文章没有 content_html，改抓文章页正文。
        content_html = meta.get("content_html", "")
        if content_html:
            html = ('<html><body><div id="js_content">'
                    + content_html + '</div></body></html>')
        else:
            html = fetch_html(meta.get("link", ""))
        return parse_article(
            html, url=meta.get("link", ""), title_hint=meta.get("title", ""),
            publish_time_hint=meta.get("create_time"),
            digest_hint=meta.get("digest", ""),
            cover_url_hint=meta.get("cover_url", ""),
        )

    # 第 4 周：同名序号在一次导出运行内统一分配
    with filename_run():
        exported, failed, skipped = _export_metas(merged.merged, state, force,
                                                   _to_article)
    _write_index(merged.merged, state)  # 导出后重写索引，补上本地文件与状态
    _summarize(exported, failed, skipped)
    return exported


# ------------------------------------------------------------------ 增量导出
def _export_metas(metas: list[dict[str, Any]], state: SyncState, force: bool,
                  to_article: Callable[[dict[str, Any]], Article]
                  ) -> tuple[list[Path], list[str], int]:
    """按增量状态导出一批文章，返回（导出的文件，失败的标题，跳过的篇数）。

    - 未变更的文章直接跳过（force=True 时全部重导）；
    - 每篇成功后立即写状态文件，中断后下次运行可从断点续跑；
    - 失败的文章在末尾单独重试一次，仍失败的记入状态文件，下次运行再试。
    """
    total = len(metas)
    todo: list[tuple[int, dict[str, Any]]] = []
    skipped = 0
    for idx, meta in enumerate(metas, 1):
        key = article_key(meta)
        if not force and state.is_up_to_date(key, article_time(meta)):
            skipped += 1
            continue
        todo.append((idx, meta))
    if skipped:
        logger.info("增量同步：跳过 %s 篇未变更文章", skipped)

    exported: list[Path] = []
    failed: list[tuple[dict[str, Any], str]] = []  # (meta, 标题)

    def _do_once(meta: dict[str, Any]) -> list[Path]:
        article = to_article(meta)
        paths = export_article(article)
        # 第 4 周：状态文件里记相对输出根目录的路径（含 YYYY-MM/ 子目录）
        # 与封面相对路径，供统一索引的本地文件 / 封面文件 / docx / pdf 列用
        cover_path = getattr(article, "cover_path", None)
        state.mark_exported(article_key(meta), meta.get("title", ""),
                            article_time(meta), [_rel_path(p) for p in paths],
                            channels=meta.get("channels"),
                            cover=_rel_path(cover_path) if cover_path else None)
        return paths

    for pos, (idx, meta) in enumerate(todo, 1):
        title = meta.get("title", "")
        logger.info("[%s/%s] 导出文章：%s", idx, total, title)
        try:
            exported.extend(_do_once(meta))
        except Exception as e:  # noqa: BLE001 单篇失败不中断整体
            logger.error("文章《%s》导出失败：%s", title, e)
            failed.append((meta, title))
        if pos < len(todo):
            time.sleep(settings.article_interval + random.uniform(0, 2))

    if failed:
        logger.info("失败 %s 篇，等待 10 秒后单独重试一次", len(failed))
        time.sleep(10)
        retry, failed = failed, []
        for meta, title in retry:
            try:
                exported.extend(_do_once(meta))
                logger.info("重试成功：%s", title)
            except Exception as e:  # noqa: BLE001 重试失败记入状态，下次再试
                logger.error("文章《%s》重试仍失败：%s", title, e)
                failed.append((meta, title))
                state.mark_failed(article_key(meta), title, str(e))

    return exported, [title for _, title in failed], skipped


# ------------------------------------------------------------------ 工具
def _write_index(metas: list[dict], state: SyncState | None = None) -> None:
    """写统一索引 output/index.csv（第 3 周格式，见 dedup.write_index）。"""
    write_index(metas, settings.output_dir / INDEX_FILENAME, state=state)


def _log_duplicates(merged: MergeResult) -> None:
    """把本次合并去重掉的重复项记入 output/dedup.log。"""
    if not merged.duplicates:
        return
    log_path = settings.output_dir / DEDUP_LOG_FILENAME
    write_dedup_log(merged.duplicates, log_path)
    logger.info("去重 %s 篇，详情见 %s", len(merged.duplicates), log_path)


def _read_urls_file(path: str) -> list[str]:
    with open(path, encoding="utf-8") as f:
        return [line.strip() for line in f
                if line.strip() and not line.lstrip().startswith("#")]


def run_dedupe(urls_file: str | None = None) -> tuple[int, int]:
    """dedupe 命令：对本地已有数据做多通道去重合并，生成统一索引。

    不联网、不登录。合并对象：
      - 状态文件 output/.sync_state.json 里的全部文章（此前各通道
        导出时攒下的记录，含已导出与导出失败的）；
      - --urls-file 给的额外链接（通道 article 的补漏列表）。
    合并后：统一索引 output/index.csv 重写；去重掉的重复项记入
    output/dedup.log，状态文件里对应的重复 key 清理掉，保留项的
    来源通道补写回状态文件。返回（合并后篇数，去重篇数）。
    """
    settings.ensure_dirs()
    state = SyncState()
    metas = state.entries_as_metas()
    extra: list[dict[str, Any]] = []
    if urls_file:
        extra = [{"link": u} for u in _read_urls_file(urls_file)]
        logger.info("补漏列表：%s 个链接", len(extra))
    merged = merge_channels(("", metas), ("article", extra))

    # 状态文件与索引保持一致：清理被去重掉的重复 key，补写保留项的通道
    for dup in merged.duplicates:
        if dup.dropped_key and dup.dropped_key != dup.kept_key:
            state.remove(dup.dropped_key)
    for meta in merged.merged:
        channels = meta.get("channels") or []
        if channels:
            state.set_channels(article_key(meta), channels)

    _write_index(merged.merged, state)
    _log_duplicates(merged)
    logger.info("去重合并完成：合并后 %s 篇，去重 %s 篇，统一索引 %s",
                len(merged.merged), len(merged.duplicates),
                settings.output_dir / INDEX_FILENAME)
    return len(merged.merged), len(merged.duplicates)


def _summarize(exported: list[Path], failed: list[str], skipped: int = 0) -> None:
    logger.info("导出完成：成功 %s 个文件，跳过未变更 %s 篇，失败 %s 篇",
                len(exported), skipped, len(failed))
    if failed:
        logger.warning("失败清单（下次运行会自动重试）：%s", "；".join(failed))


# ------------------------------------------------------------------ 入口
def run_export(urls: list[str] | None = None, force: bool = False) -> list[Path]:
    """统一导出入口：按 settings.channel 分派通道。

    force=True 时忽略增量同步状态，全量重新导出（仅 api / official 通道；
    article 通道按给定链接逐篇直抓，不适用增量跳过）。
    """
    settings.ensure_dirs()

    # 第 4 周：导出结束把本轮图片去重命中写入 output/images.log
    try:
        channel = settings.channel
        if channel == "article":
            return _run_article_channel(urls or [])
        if channel == "api":
            return _run_api_channel(force)
        if channel == "official":
            return _run_official_channel(force)

        logger.warning("未知通道 %r，回退到 api 通道", channel)
        return _run_api_channel(force)
    finally:
        flush_image_dedup_log(settings.output_dir)
