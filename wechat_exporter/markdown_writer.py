"""Markdown 导出模块：把结构化 Article 渲染为 Markdown 文件。

排版策略：
  - 标题 → `#`/`##` 等 ATX 标题
  - 元信息（发布时间/摘要/原文链接）→ 引用块
  - 正文段落 → 普通段落，保留加粗/斜体
  - 引用块 → `>` 前缀，列表 → `-`，图片 → 相对路径

第 4 周：md 命名保持现状不变（`日期-标题-vX.X.md`），
但同样按首次发表时间进 `YYYY-MM/` 子目录归档，同日同名时
由分配器加 `-01` … 序号；有封面时在元信息区后加一行封面引用。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from .config import settings
from .naming import (archive_month, current_allocator, resolve_output_path,
                     sanitize_filename as _sanitize_filename)
from .parser import Article, Block

__all__ = ["build_markdown", "_sanitize_filename"]

logger = logging.getLogger("dwechatword.markdown_writer")


def _inline_md(runs) -> str:
    """把行内 runs 拼接为 Markdown 行内片段。"""
    out: list[str] = []
    for r in runs:
        t = r.text
        if r.bold and r.italic:
            t = f"***{t}***"
        elif r.bold:
            t = f"**{t}**"
        elif r.italic:
            t = f"*{t}*"
        out.append(t)
    return "".join(out)


def build_markdown(article: Article, out_dir: Path | None = None,
                   allocator=None) -> Path:
    """渲染 Markdown。

    命名保持现状（`日期-标题-vX.X.md`），但按月归档进 `YYYY-MM/` 子目录；
    同日同名时由分配器加 `-01` … 序号。有封面时在元信息区后加一行引用。
    """
    out_dir = out_dir or settings.output_dir

    lines: list[str] = []
    lines.append(f"# {article.title}")
    lines.append("")
    lines.append(f"> 发布时间：{article.publish_time or '未知'}")
    if article.digest:
        lines.append(f"> 摘要：{article.digest}")
    if article.url:
        lines.append(f"> 原文链接：{article.url}")
    lines.append("")

    # 封面图（有才写）：元信息区之后、正文之前，相对路径引用
    # （md 文件在 output/<YYYY-MM>/，封面在 output/covers/，
    #  相对路径形如 ../covers/<哈希>.jpg；落盘目录在下面才确定，
    #  这里先按归档月份算相对路径）
    cover_rel = ""
    if article.cover_path and Path(article.cover_path).exists():
        month_dir = out_dir / archive_month(article.publish_time)
        cover_rel = os.path.relpath(str(article.cover_path), str(month_dir))
    if cover_rel:
        lines.append(f"![封面]({cover_rel})")
        lines.append("")

    for block in article.blocks:
        if block.type == "image" and block.image_path:
            # 使用相对于 md 文件的相对路径
            try:
                rel = block.image_path.relative_to(out_dir)
            except ValueError:
                rel = block.image_path.name
            lines.append(f"![图片]({rel.as_posix()})")
            lines.append("")
            continue

        if not block.runs:
            continue

        text = _inline_md(block.runs)
        if block.type == "heading":
            lines.append(f"{'#' * (min(block.level + 1, 6))} {text}")
        elif block.type == "quote":
            for seg in text.split("\n"):
                lines.append(f"> {seg}")
        elif block.type == "list_item":
            lines.append(f"- {text}")
        else:
            lines.append(text)
        lines.append("")

    # md 命名保持现状：日期-标题-版本号.md；按月归档进 YYYY-MM/ 子目录
    out_path = resolve_output_path(
        out_dir, article.title, article.publish_time, "md",
        allocator=allocator or current_allocator(),
        version_suffix=f"-{settings.doc_version}")
    out_path.write_text("\n".join(lines), encoding="utf-8")
    logger.info("已导出 Markdown：%s", out_path.name)
    return out_path
