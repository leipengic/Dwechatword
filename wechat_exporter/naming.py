"""第 4 周：导出命名与归档。

命名规则（2026-12-26 用户定）：
  - docx / pdf：`首次发表时间-文章标题.<扩展名>`，如
    `2023-11-15-标题.docx` / `2023-11-15-标题.pdf`，两版本同名仅后缀不同；
    不再带 `-版本号` 后缀。
  - md：命名保持现状不变（`日期-标题-vX.X.md`）。
  - 同日同名文章：第一次导出的保持原名，后面的依次加 `-01`、`-02` …
    序号（`2023-11-15-标题-01.docx`）；docx 与 pdf 取同一序号。
  - 时间取文章首次发表时间（`YYYY-MM-DD`）；取不到时用 `unknown-date`。

归档：输出按首次发表时间的 `YYYY-MM` 子目录归档
（`output/2023-11/2023-11-15-标题.docx`）；取不到时间时进 `unknown/`。

同名序号用 `FilenameAllocator` 在一次导出运行内分配
（`filename_run()` 上下文，见 pipeline 通道入口）；跨运行重导
同一篇文章时分配器是新的，会覆盖同名旧文件，不会无限产生 `-01`。
"""

from __future__ import annotations

import contextlib
import contextvars
import re
from datetime import datetime
from pathlib import Path

UNKNOWN_DATE = "unknown-date"
UNKNOWN_MONTH = "unknown"

_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")


def sanitize_filename(name: str, max_len: int = 60) -> str:
    """文件名清洗：去掉 Windows / URL 非法字符，截断过长标题。"""
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", name).strip(" .")
    return name[:max_len] or "untitled"


def parse_publish_date(publish_time) -> str:
    """从发布时间解析出日期部分（YYYY-MM-DD）。

    接受 `YYYY-MM-DD HH:MM` / `YYYY-MM-DD` 字符串、时间戳（秒），
    以及 `create_time` 风格的数值；解析失败返回 `unknown-date`。
    """
    if isinstance(publish_time, (int, float)) and publish_time > 0:
        try:
            return datetime.fromtimestamp(publish_time).strftime("%Y-%m-%d")
        except (ValueError, OSError, OverflowError):
            return UNKNOWN_DATE
    text = str(publish_time or "").strip()
    m = _DATE_RE.match(text)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return UNKNOWN_DATE


def archive_month(publish_time) -> str:
    """首次发表时间所在的归档月份（YYYY-MM）；取不到返回 `unknown`。"""
    date = parse_publish_date(publish_time)
    return date[:7] if date != UNKNOWN_DATE else UNKNOWN_MONTH


def build_stem(title: str, publish_time) -> str:
    """docx / pdf 共用的文件主名：`YYYY-MM-DD-标题`（不带版本号）。"""
    return f"{parse_publish_date(publish_time)}-{sanitize_filename(title)}"


def resolve_output_path(out_dir: Path, title: str, publish_time,
                        ext: str, allocator: "FilenameAllocator | None" = None,
                        version_suffix: str = "") -> Path:
    """算出单篇导出文件的完整落盘路径（含按月归档子目录与同名序号）。

    out_dir 是输出根目录（如 output/）；实际文件落在
    `out_dir/<YYYY-MM>/` 下。version_suffix 仅 md 用
    （如 `-v1.0`，保持 md 现状命名）；docx / pdf 传空。
    """
    month_dir = out_dir / archive_month(publish_time)
    month_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{build_stem(title, publish_time)}{version_suffix}.{ext}"
    if allocator is not None:
        filename = allocator.allocate(filename)
    return month_dir / filename


class FilenameAllocator:
    """一次导出运行内的同名文件分配器。

    同一文件名第一次出现保持原名，之后依次加 `-01`、`-02` …
    只认文件名（含日期主名），不认扩展名——docx 与 pdf 同主名时
    各自按自己的扩展名去重，同一篇文章的两个版本自然取到同一序号。
    """

    def __init__(self) -> None:
        self._used: set[str] = set()

    def allocate(self, filename: str) -> str:
        if filename not in self._used:
            self._used.add(filename)
            return filename
        stem, dot, ext = filename.rpartition(".")
        base = stem if dot else filename
        suffix = f".{ext}" if dot else ""
        n = 1
        while True:
            candidate = f"{base}-{n:02d}{suffix}"
            if candidate not in self._used:
                self._used.add(candidate)
                return candidate
            n += 1


# 当前导出运行的分配器（pipeline 通道入口用 filename_run() 设置，
# 各导出器通过 current_allocator() 取用；直接调导出器时为 None，
# 即不做跨文章的同名序号处理）。
_current_allocator: contextvars.ContextVar[FilenameAllocator | None] = (
    contextvars.ContextVar("dwechatword_allocator", default=None))


@contextlib.contextmanager
def filename_run():
    """一次导出运行的同名分配上下文（供 pipeline 通道入口使用）。"""
    allocator = FilenameAllocator()
    token = _current_allocator.set(allocator)
    try:
        yield allocator
    finally:
        _current_allocator.reset(token)


def current_allocator() -> FilenameAllocator | None:
    return _current_allocator.get()
