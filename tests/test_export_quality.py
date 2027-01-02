"""第 4 周（导出质量 v2.4.0）离线测试：不联网、不扫码、不读 .env。

覆盖：命名规则（docx/pdf 去版本号、md 不变、同名序号、时间格式）、
封面缺失容错与封面引用、按月归档、图片去重（URL / 内容哈希）、
统一索引新增四列（封面文件、docx 文件、pdf 文件、归档月份）。
"""

from __future__ import annotations

import base64
import csv
from datetime import datetime
from pathlib import Path

import pytest

from wechat_exporter import dedup
from wechat_exporter.dedup import write_index
from wechat_exporter.images import (fetch_cover, flush_image_dedup_log,
                                    reset_image_store, store_image)
from wechat_exporter.naming import (FilenameAllocator, archive_month,
                                    build_stem, parse_publish_date,
                                    resolve_output_path)
from wechat_exporter.parser import Article, Block, Run, parse_article
from wechat_exporter.sync_state import SyncState, article_key

# 1x1 透明 PNG（测试用封面 / 图片字节）
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
PNG_1X1_OTHER = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


@pytest.fixture(autouse=True)
def _clean_image_store():
    reset_image_store()
    yield
    reset_image_store()


def _article(title: str = "测试标题", publish_time: str = "2023-11-15 10:30",
             **kwargs) -> Article:
    return Article(title=title, publish_time=publish_time,
                   url="https://mp.weixin.qq.com/s/test",
                   blocks=[Block(type="paragraph", runs=[Run("正文")])],
                   **kwargs)


# ------------------------------------------------------------------ 命名规则
def test_parse_publish_date_formats():
    assert parse_publish_date("2023-11-15 10:30") == "2023-11-15"
    assert parse_publish_date("2023-11-15") == "2023-11-15"
    assert parse_publish_date(1700000000) == datetime.fromtimestamp(
        1700000000).strftime("%Y-%m-%d")
    assert parse_publish_date("") == "unknown-date"
    assert parse_publish_date("garbage") == "unknown-date"
    assert parse_publish_date(None) == "unknown-date"


def test_archive_month():
    assert archive_month("2023-11-15 10:30") == "2023-11"
    assert archive_month("") == "unknown"


def test_build_stem_has_no_version_suffix():
    assert build_stem("标题", "2023-11-15 10:30") == "2023-11-15-标题"
    assert "v1.0" not in build_stem("标题", "2023-11-15")


def test_filename_allocator_numbering():
    alloc = FilenameAllocator()
    assert alloc.allocate("2023-11-15-标题.docx") == "2023-11-15-标题.docx"
    assert alloc.allocate("2023-11-15-标题.docx") == "2023-11-15-标题-01.docx"
    assert alloc.allocate("2023-11-15-标题.docx") == "2023-11-15-标题-02.docx"
    # 不同扩展名各自去重，同一篇文章的 docx 与 pdf 取同一序号
    assert alloc.allocate("2023-11-15-标题.pdf") == "2023-11-15-标题.pdf"
    assert alloc.allocate("2023-11-15-标题.pdf") == "2023-11-15-标题-01.pdf"
    # 不同日期不冲突
    assert alloc.allocate("2023-11-16-标题.docx") == "2023-11-16-标题.docx"


def test_resolve_output_path_month_dir(tmp_path: Path):
    out = resolve_output_path(tmp_path, "标题", "2023-11-15 10:30", "docx")
    assert out == tmp_path / "2023-11" / "2023-11-15-标题.docx"
    assert out.parent.exists()
    unknown = resolve_output_path(tmp_path, "标题", "", "docx")
    assert unknown.parent.name == "unknown"


# ------------------------------------------------------------------ 导出器命名与归档
def test_docx_new_naming_and_month_dir(tmp_path: Path):
    from wechat_exporter.docx_writer import build_docx
    path = build_docx(_article(), out_dir=tmp_path)
    assert path == tmp_path / "2023-11" / "2023-11-15-测试标题.docx"
    assert path.exists()
    assert "-v1.0" not in path.name


def test_markdown_naming_unchanged_but_archived(tmp_path: Path):
    from wechat_exporter.markdown_writer import build_markdown
    path = build_markdown(_article(), out_dir=tmp_path)
    # md 命名不变：仍带 -版本号后缀
    assert path == tmp_path / "2023-11" / "2023-11-15-测试标题-v1.0.md"
    assert path.exists()


def test_same_day_same_title_gets_numbered(tmp_path: Path, monkeypatch):
    """同日同名两篇文章：第二篇 docx 与 pdf 都加 -01。"""
    from wechat_exporter import pipeline
    from wechat_exporter.docx_writer import build_docx
    from wechat_exporter.naming import filename_run
    from wechat_exporter.pdf_writer import build_pdf

    monkeypatch.setattr(pipeline.settings, "export_formats", "word,pdf")
    pytest.importorskip("weasyprint")

    with filename_run():
        p1 = build_docx(_article(), out_dir=tmp_path)
        q1 = build_pdf(_article(), out_dir=tmp_path)
        p2 = build_docx(_article(), out_dir=tmp_path)
        q2 = build_pdf(_article(), out_dir=tmp_path)
    assert p1.name == "2023-11-15-测试标题.docx"
    assert q1.name == "2023-11-15-测试标题.pdf"
    assert p2.name == "2023-11-15-测试标题-01.docx"
    assert q2.name == "2023-11-15-测试标题-01.pdf"


def test_pdf_builds_with_new_naming(tmp_path: Path):
    pytest.importorskip("weasyprint")
    from wechat_exporter.pdf_writer import build_pdf
    path = build_pdf(_article(), out_dir=tmp_path)
    assert path == tmp_path / "2023-11" / "2023-11-15-测试标题.pdf"
    assert path.exists() and path.stat().st_size > 0


# ------------------------------------------------------------------ 封面图
def test_parse_article_extracts_og_image_cover():
    html = """<html><head>
    <meta property="og:image" content="https://mmbiz.qpic.cn/cover.jpg"/>
    </head><body><h1 id="activity-name">有封面</h1>
    <div id="js_content"><p>正文</p></div></body></html>"""
    art = parse_article(html, url="https://mp.weixin.qq.com/s/x")
    assert art.cover_url == "https://mmbiz.qpic.cn/cover.jpg"


def test_parse_article_cover_url_hint_and_missing():
    html = ('<html><body><h1 id="activity-name">T</h1>'
            '<div id="js_content"><p>正文</p></div></body></html>')
    assert parse_article(html, cover_url_hint="https://x/cover.png").cover_url == \
        "https://x/cover.png"
    assert parse_article(html).cover_url == ""


def test_fetch_cover_content_hash_naming_and_reuse(tmp_path: Path):
    covers = tmp_path / "covers"
    fake_fetch = lambda url: (PNG_1X1, "image/png")  # noqa: E731
    p1 = fetch_cover("https://x/cover1.jpg", covers, downloader=fake_fetch)
    p2 = fetch_cover("https://y/other-name.jpg", covers, downloader=fake_fetch)
    assert p1 is not None and p1.parent == covers
    assert p1 == p2  # 不同 URL、同一内容只存一份
    assert len(list(covers.iterdir())) == 1


def test_fetch_cover_failure_returns_none(tmp_path: Path):
    def boom(url):  # noqa: ARG001
        raise RuntimeError("断网")
    assert fetch_cover("https://x/cover.jpg", tmp_path / "covers",
                       downloader=boom) is None
    assert fetch_cover("", tmp_path / "covers") is None


def test_docx_and_md_reference_cover(tmp_path: Path):
    from docx import Document
    from wechat_exporter.docx_writer import build_docx
    from wechat_exporter.markdown_writer import build_markdown

    cover = tmp_path / "covers" / "abc.jpg"
    cover.parent.mkdir()
    cover.write_bytes(PNG_1X1)
    art = _article(cover_path=cover)

    docx_path = build_docx(art, out_dir=tmp_path)
    doc = Document(str(docx_path))
    assert len(doc.inline_shapes) == 1  # 封面已插进 Word

    md_path = build_markdown(art, out_dir=tmp_path)
    content = md_path.read_text(encoding="utf-8")
    assert "![封面](../covers/abc.jpg)" in content


def test_export_without_cover_still_works(tmp_path: Path, monkeypatch):
    """无封面（cover_url 为空 / 下载失败）时不报错，照常导出。"""
    from wechat_exporter import pipeline
    monkeypatch.setattr(pipeline, "fetch_cover", lambda url, d: None)
    monkeypatch.setattr(pipeline.settings, "export_formats", "word,md")
    art = _article(cover_url="https://x/cover.jpg")
    paths = pipeline.export_article(art, out_dir=tmp_path)
    assert len(paths) == 2
    assert all(p.exists() for p in paths)
    assert art.cover_path is None
    md = [p for p in paths if p.suffix == ".md"][0]
    assert "封面" not in md.read_text(encoding="utf-8")


# ------------------------------------------------------------------ 图片去重
def test_store_image_same_url_downloaded_once(tmp_path: Path):
    calls: list[str] = []

    def fake_fetch(url):
        calls.append(url)
        return PNG_1X1, "image/png"

    cache = tmp_path / "cache"
    p1 = store_image("https://x/a.jpg", cache, fetcher=fake_fetch)
    p2 = store_image("https://x/a.jpg", cache, fetcher=fake_fetch)
    assert p1 == p2 and len(calls) == 1
    assert len(list(cache.iterdir())) == 1


def test_store_image_same_content_different_url(tmp_path: Path):
    cache = tmp_path / "cache"
    fake_fetch = lambda url: (PNG_1X1, "image/png")  # noqa: E731
    p1 = store_image("https://x/a.jpg", cache, fetcher=fake_fetch)
    p2 = store_image("https://y/b.jpg?wx_fmt=png", cache, fetcher=fake_fetch)
    assert p1 == p2
    assert len(list(cache.iterdir())) == 1


def test_store_image_different_content_two_files(tmp_path: Path):
    cache = tmp_path / "cache"
    by_url = {"https://x/a.jpg": PNG_1X1, "https://x/b.jpg": PNG_1X1_OTHER}
    fake_fetch = lambda url: (by_url[url], "image/png")  # noqa: E731
    p1 = store_image("https://x/a.jpg", cache, fetcher=fake_fetch)
    p2 = store_image("https://x/b.jpg", cache, fetcher=fake_fetch)
    assert p1 != p2
    assert len(list(cache.iterdir())) == 2


def test_store_image_failure_returns_none(tmp_path: Path):
    def boom(url):  # noqa: ARG001
        raise RuntimeError("断网")
    assert store_image("https://x/a.jpg", tmp_path / "cache",
                       fetcher=boom) is None


def test_image_dedup_log_written(tmp_path: Path):
    cache = tmp_path / "cache"
    fake_fetch = lambda url: (PNG_1X1, "image/png")  # noqa: E731
    store_image("https://x/a.jpg", cache, fetcher=fake_fetch)
    store_image("https://y/b.jpg", cache, fetcher=fake_fetch)  # 同内容去重
    n = flush_image_dedup_log(tmp_path)
    assert n == 1
    log = (tmp_path / "images.log").read_text(encoding="utf-8")
    assert "图片去重" in log and "https://y/b.jpg" in log
    assert flush_image_dedup_log(tmp_path) == 0  # 已清空，不重复写


# ------------------------------------------------------------------ 统一索引新列
def _meta(title, link, create_time, **kw):
    m = {"title": title, "link": link, "create_time": create_time,
         "update_time": create_time, "channels": ["api"]}
    m.update(kw)
    return m


def test_write_index_new_columns_from_state(tmp_path: Path):
    state = SyncState(tmp_path / "state.json")
    meta = _meta("已导出", "https://mp.weixin.qq.com/s/done", 1700000000)
    state.mark_exported(
        article_key(meta), "已导出", 1700000000,
        ["2023-11/2023-11-15-已导出.docx",
         "2023-11/2023-11-15-已导出.pdf",
         "2023-11/2023-11-15-已导出-v1.0.md"],
        channels=["api"], cover="covers/abc123.jpg")

    index_path = tmp_path / "index.csv"
    write_index([meta], index_path, state=state)
    rows = list(csv.DictReader(index_path.open(encoding="utf-8-sig")))
    assert list(rows[0].keys()) == dedup.INDEX_COLUMNS
    row = rows[0]
    assert row["本地文件"] == ("2023-11/2023-11-15-已导出.docx;"
                              "2023-11/2023-11-15-已导出.pdf;"
                              "2023-11/2023-11-15-已导出-v1.0.md")
    assert row["封面文件"] == "covers/abc123.jpg"
    assert row["docx 文件"] == "2023-11/2023-11-15-已导出.docx"
    assert row["pdf 文件"] == "2023-11/2023-11-15-已导出.pdf"
    assert row["归档月份"] == "2023-11"
    assert row["状态"] == "已导出"


def test_write_index_new_columns_from_meta_without_state(tmp_path: Path):
    """通道 article 的本次导出记录：无状态文件时从 meta 自身取文件与封面。"""
    meta = _meta("直抓文", "https://mp.weixin.qq.com/s/z", 1700000000,
                 channels=["article"],
                 files=["2023-11/2023-11-15-直抓文.docx"],
                 cover="covers/c1.jpg", archive_month="2023-11")
    index_path = tmp_path / "index.csv"
    write_index([meta], index_path)
    row = list(csv.DictReader(index_path.open(encoding="utf-8-sig")))[0]
    assert row["docx 文件"] == "2023-11/2023-11-15-直抓文.docx"
    assert row["pdf 文件"] == ""
    assert row["封面文件"] == "covers/c1.jpg"
    assert row["归档月份"] == "2023-11"


def test_write_index_sort_order_unchanged(tmp_path: Path):
    """前八列与首次发表时间升序排序保持第 3 周不变。"""
    metas = [
        _meta("晚的", "https://x/late", 1700000200),
        _meta("早的", "https://x/early", 1700000000),
    ]
    index_path = tmp_path / "index.csv"
    write_index(metas, index_path)
    rows = list(csv.DictReader(index_path.open(encoding="utf-8-sig")))
    assert [r["标题"] for r in rows] == ["早的", "晚的"]
    assert rows[0]["归档月份"] == "2023-11"


# ------------------------------------------------------------------ 流水线集成
def test_article_channel_same_title_numbered_and_indexed(tmp_path: Path,
                                                         monkeypatch):
    """通道 article：同日同名两篇直抓，第二篇文件名加 -01，索引有新列。"""
    from wechat_exporter import pipeline
    from wechat_exporter.config import settings

    monkeypatch.setattr(settings, "output_dir", tmp_path)
    monkeypatch.setattr(settings, "export_formats", "word,md")
    monkeypatch.setattr(pipeline, "get_session", lambda auto_login: None)
    monkeypatch.setattr(pipeline.time, "sleep", lambda *a: None)
    monkeypatch.setattr(pipeline, "fetch_cover", lambda url, d: None)

    class FakeFetcher:
        def fetch_article(self, url: str) -> str:
            return "<html></html>"

    monkeypatch.setattr(pipeline, "build_fetcher_from_session",
                        lambda session: FakeFetcher())
    monkeypatch.setattr(pipeline, "parse_article",
                        lambda html, url: Article(
                            title="连载", publish_time="2023-11-15 09:00",
                            url=url))

    pipeline._run_article_channel([
        "https://mp.weixin.qq.com/s/one",
        "https://mp.weixin.qq.com/s/two",
    ])
    docx_files = sorted((tmp_path / "2023-11").glob("*.docx"))
    assert {p.name for p in docx_files} == {
        "2023-11-15-连载.docx", "2023-11-15-连载-01.docx"}
    rows = list(csv.DictReader(
        (tmp_path / "index.csv").open(encoding="utf-8-sig")))
    assert len(rows) == 2
    assert rows[0]["docx 文件"] == "2023-11/2023-11-15-连载.docx"
    assert rows[1]["docx 文件"] == "2023-11/2023-11-15-连载-01.docx"
    assert all(r["归档月份"] == "2023-11" for r in rows)
