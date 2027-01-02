"""多通道去重合并（第 3 周）离线测试：不联网，验证链接规范化、
跨通道合并、统一索引与补漏逻辑。"""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from wechat_exporter import dedup
from wechat_exporter.config import settings
from wechat_exporter.dedup import (
    article_fingerprint,
    fill_gaps,
    merge_channels,
    normalize_link,
    normalize_title,
    write_dedup_log,
    write_index,
)
from wechat_exporter.sync_state import SyncState, article_key


def _meta(title: str, link: str = "", create_time: int = 1700000000,
          update_time: int | None = None, media_id: str = "",
          content_html: str = "", channels: list[str] | None = None) -> dict:
    meta = {"title": title, "link": link, "create_time": create_time,
            "update_time": update_time if update_time is not None else create_time,
            "media_id": media_id, "content_html": content_html}
    if channels is not None:
        meta["channels"] = channels
    return meta


# ------------------------------------------------------------------ 链接规范化
def test_normalize_link_http_https_same():
    assert normalize_link("https://mp.weixin.qq.com/s/abc") == \
        normalize_link("http://mp.weixin.qq.com/s/abc")


def test_normalize_link_drops_tracking_params():
    assert normalize_link(
        "https://mp.weixin.qq.com/s/abc?scene=1&srcid=123&from=singlemessage"
    ) == "mp.weixin.qq.com/s/abc"


def test_normalize_link_drops_fragment_and_trailing_slash():
    assert normalize_link("https://example.com/a/b/#frag") == "example.com/a/b"
    assert normalize_link("https://example.com/a/b/") == "example.com/a/b"


def test_normalize_link_drops_utm_and_sorts_params():
    assert normalize_link(
        "https://example.com/p?b=2&utm_source=wx&a=1") == "example.com/p?a=1&b=2"


def test_normalize_link_weixin_query_form_keeps_identity_params():
    # /s?__biz=..&mid=..&idx=..&sn=.. 形式的链接靠这几个参数标识文章
    assert normalize_link(
        "https://mp.weixin.qq.com/s?__biz=MzA&mid=100&idx=1&sn=x&scene=1"
    ) == "mp.weixin.qq.com/s?__biz=MzA&idx=1&mid=100&sn=x"


def test_normalize_link_empty_and_case():
    assert normalize_link("") == ""
    assert normalize_link("HTTPS://MP.WEIXIN.QQ.COM/s/AbC") == \
        "mp.weixin.qq.com/s/AbC"


def test_normalize_title_collapses_spaces():
    assert normalize_title("  标题　A  B ") == normalize_title("标题 A B")


def test_article_fingerprint_prefers_link_then_title_time():
    assert article_fingerprint(_meta("A", link="https://mp.weixin.qq.com/s/abc")) == \
        "link:mp.weixin.qq.com/s/abc"
    assert article_fingerprint(_meta("标题", create_time=1700000000)) == \
        "title_time:标题|2023-11-14"
    assert article_fingerprint({"title": ""}) == ""


# ------------------------------------------------------------------ 跨通道合并
def test_merge_same_link_different_tracking_params():
    result = merge_channels(
        ("api", [_meta("文章一", link="https://mp.weixin.qq.com/s/abc?scene=1")]),
        ("official", [_meta("文章一", link="http://mp.weixin.qq.com/s/abc?srcid=9")]),
    )
    assert len(result.merged) == 1
    assert result.merged[0]["channels"] == ["api", "official"]
    assert len(result.duplicates) == 1
    assert result.duplicates[0].reason == "same_link"
    assert result.filled_count == 0  # 两通道都有，不算补漏


def test_merge_keeps_earliest_create_time_and_merges_media_id():
    result = merge_channels(
        ("official", [_meta("旧文", link="https://mp.weixin.qq.com/s/abc",
                            create_time=1700000000, media_id="m1",
                            content_html="<p>正文</p>")]),
        ("api", [_meta("旧文", link="https://mp.weixin.qq.com/s/abc",
                       create_time=1600000000)]),
    )
    assert len(result.merged) == 1
    kept = result.merged[0]
    assert kept["create_time"] == 1600000000      # 保留最早的首次发表时间
    assert kept["media_id"] == "m1"               # media_id 从另一份补过来
    assert kept["content_html"] == "<p>正文</p>"  # 正文更完整的那份胜出
    assert set(kept["channels"]) == {"official", "api"}


def test_merge_title_time_secondary_only_when_link_missing():
    # 一方没有链接：标题相同 + 同一天发表 → 合并
    result = merge_channels(
        ("official", [_meta("无链接文章", link="https://mp.weixin.qq.com/s/abc")]),
        ("api", [_meta("无链接文章", link="", create_time=1700000000)]),
    )
    assert len(result.merged) == 1
    assert result.duplicates[0].reason == "same_title_time"

    # 双方链接都在但不同：标题相同、同日发表也不合并（可能是同名不同文）
    result = merge_channels(
        ("official", [_meta("同名文章", link="https://mp.weixin.qq.com/s/aaa")]),
        ("api", [_meta("同名文章", link="https://mp.weixin.qq.com/s/bbb")]),
    )
    assert len(result.merged) == 2
    assert result.duplicates == []

    # 标题相同但不同天发表：不合并
    result = merge_channels(
        ("official", [_meta("连载", link="", create_time=1700000000)]),
        ("api", [_meta("连载", link="", create_time=1700000000 + 86400)]),
    )
    assert len(result.merged) == 2


def test_merge_three_channels_and_third_copy_links_to_keeper():
    # 同一篇文章在三个通道各出现一次（含二次判定合并进来的副本链接）
    result = merge_channels(
        ("api", [_meta("三通道", link="https://mp.weixin.qq.com/s/abc?scene=1")]),
        ("official", [_meta("三通道", link="https://mp.weixin.qq.com/s/abc")]),
        ("article", [_meta("三通道", link="https://mp.weixin.qq.com/s/abc?srcid=5")]),
    )
    assert len(result.merged) == 1
    assert set(result.merged[0]["channels"]) == {"api", "official", "article"}
    assert len(result.duplicates) == 2


# ------------------------------------------------------------------ 补漏
def test_fill_gaps_official_missing_filled_by_api():
    official = [_meta("素材库有", link="https://mp.weixin.qq.com/s/a",
                      create_time=1700000000)]
    api = [
        _meta("素材库有", link="https://mp.weixin.qq.com/s/a",
              create_time=1700000000),
        _meta("群发历史旧文", link="https://mp.weixin.qq.com/s/old",
              create_time=1600000000),
    ]
    result = fill_gaps(("official", official), ("api", api))
    assert len(result.merged) == 2
    assert result.filled_count == 1  # 仅 api 有的 1 篇被补进来
    titles = [m["title"] for m in result.merged]
    assert "群发历史旧文" in titles
    old = [m for m in result.merged if m["title"] == "群发历史旧文"][0]
    assert old["channels"] == ["api"]


# ------------------------------------------------------------------ 统一索引
def test_write_index_columns_channels_and_state(tmp_path: Path):
    state = SyncState(tmp_path / "state.json")
    done = _meta("已导出", link="https://mp.weixin.qq.com/s/done",
                 create_time=1700000000)
    state.mark_exported(article_key(done), "已导出", 1700000000,
                        ["2023-11-14-已导出-v1.0.docx"], channels=["api"])
    bad = _meta("失败的", link="https://mp.weixin.qq.com/s/bad",
                create_time=1700000100)
    state.mark_failed(article_key(bad), "失败的", "网络超时")

    metas = [
        _meta("已导出", link="https://mp.weixin.qq.com/s/done",
              create_time=1700000000, channels=["api", "official"]),
        _meta("失败的", link="https://mp.weixin.qq.com/s/bad",
              create_time=1700000100, channels=["official"]),
        _meta("待导出", link="https://mp.weixin.qq.com/s/todo",
              create_time=1700000200, media_id="m9", channels=["api"]),
    ]
    index_path = tmp_path / "index.csv"
    write_index(metas, index_path, state=state)

    with index_path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 3
    assert list(rows[0].keys()) == dedup.INDEX_COLUMNS
    # 按首次发表时间升序
    assert [r["标题"] for r in rows] == ["已导出", "失败的", "待导出"]
    assert rows[0]["来源通道"] == "api+official"
    assert rows[0]["本地文件"] == "2023-11-14-已导出-v1.0.docx"
    assert rows[0]["状态"] == "已导出"
    assert rows[1]["状态"] == "导出失败"
    assert rows[2]["状态"] == "待导出"
    assert rows[2]["media_id"] == "m9"


def test_write_index_without_state(tmp_path: Path):
    index_path = tmp_path / "index.csv"
    write_index([_meta("A", link="https://x/1", channels=["article"])],
                index_path)
    rows = list(csv.DictReader(index_path.open(encoding="utf-8-sig")))
    assert rows[0]["状态"] == "待导出"
    assert rows[0]["来源通道"] == "article"


def test_write_dedup_log(tmp_path: Path):
    log_path = tmp_path / "dedup.log"
    write_dedup_log(
        [dedup.DuplicateRecord(title="重", link="https://x/2", channel="api",
                               reason="same_link", kept_title="重",
                               kept_link="https://x/1")],
        log_path)
    content = log_path.read_text(encoding="utf-8")
    assert "链接相同" in content and "去重《重》" in content


# ------------------------------------------------------------------ 状态文件
def test_article_key_uses_normalized_link():
    assert article_key(_meta("A", link="https://mp.weixin.qq.com/s/abc?scene=1")) \
        == "mp.weixin.qq.com/s/abc"
    assert article_key(_meta("A", link="http://mp.weixin.qq.com/s/abc")) == \
        "mp.weixin.qq.com/s/abc"


def test_state_migrates_old_raw_link_keys(tmp_path: Path):
    # 旧状态文件：同一篇文章因 tracking 参数不同留了两条原始链接 key
    raw = {"version": 1,
           "articles": {
               "https://mp.weixin.qq.com/s/abc?scene=1": {
                   "title": "旧文", "update_time": 1700000000,
                   "exported_at": "2026-01-01", "files": ["old1.docx"]},
               "https://mp.weixin.qq.com/s/abc?srcid=9": {
                   "title": "旧文", "update_time": 1700000100,
                   "exported_at": "2026-01-02", "files": ["old2.docx"]}},
           "failed": {}}
    path = tmp_path / "state.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    state = SyncState(path)
    # 迁移后只剩一条规范化 key，留更新时间较新的那份
    assert list(state._data["articles"].keys()) == ["mp.weixin.qq.com/s/abc"]
    assert state._data["articles"]["mp.weixin.qq.com/s/abc"]["files"] == \
        ["old2.docx"]
    assert state.is_up_to_date("mp.weixin.qq.com/s/abc", 1700000100)


def test_state_migration_unions_channels(tmp_path: Path):
    # 两条旧记录来自不同通道：迁移合并后来源通道取并集，不丢信息
    raw = {"version": 1,
           "articles": {
               "https://mp.weixin.qq.com/s/abc?scene=1": {
                   "title": "旧文", "update_time": 1700000000,
                   "exported_at": "2026-01-01", "files": ["a.docx"],
                   "channels": ["official"]},
               "https://mp.weixin.qq.com/s/abc?srcid=9": {
                   "title": "旧文", "update_time": 1700000100,
                   "exported_at": "2026-01-02", "files": ["b.docx"],
                   "channels": ["api"]}},
           "failed": {}}
    path = tmp_path / "state.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    state = SyncState(path)
    entry = state._data["articles"]["mp.weixin.qq.com/s/abc"]
    assert set(entry["channels"]) == {"official", "api"}
    assert entry["files"] == ["b.docx"]  # 仍以更新时间较新的那份为准


def test_state_channels_roundtrip(tmp_path: Path):
    state = SyncState(tmp_path / "state.json")
    key = article_key(_meta("A", link="https://x/1"))
    state.mark_exported(key, "A", 1700000100, ["a.docx"], channels=["api", "official"])
    reloaded = SyncState(tmp_path / "state.json")
    entry, _ = reloaded.lookup(key)
    assert entry["channels"] == ["api", "official"]
    metas = reloaded.entries_as_metas()
    assert metas[0]["channels"] == ["api", "official"]
    assert metas[0]["link"] == "https://x/1"


# ------------------------------------------------------------------ dedupe 命令
def test_run_dedupe_merges_state_and_writes_index(tmp_path: Path, monkeypatch):
    from wechat_exporter import pipeline

    monkeypatch.setattr(settings, "output_dir", tmp_path)
    monkeypatch.setattr(pipeline.time, "sleep", lambda *a: None)

    # 状态文件里同一篇文章留了两条记录：一条有链接，一条只有 media_id；
    # 标题相同、同一天发表 → 二次判定合并
    state = SyncState(tmp_path / ".sync_state.json")
    state.mark_exported(
        article_key(_meta("去重测试", link="https://mp.weixin.qq.com/s/abc")),
        "去重测试", 1700000000, ["a.docx"], channels=["official"])
    state.mark_exported("material:m1:去重测试", "去重测试", 1700000000,
                        ["b.docx"], channels=["api"])

    merged_count, dup_count = pipeline.run_dedupe()
    assert merged_count == 1
    assert dup_count == 1

    rows = list(csv.DictReader(
        (tmp_path / "index.csv").open(encoding="utf-8-sig")))
    assert len(rows) == 1
    assert rows[0]["标题"] == "去重测试"
    assert set(rows[0]["来源通道"].split("+")) == {"official", "api"}
    assert rows[0]["状态"] == "已导出"

    log = (tmp_path / "dedup.log").read_text(encoding="utf-8")
    assert "标题+首次发表时间相同" in log

    # 状态文件里重复的 material: key 已清理，只剩规范化链接 key
    reloaded = SyncState(tmp_path / ".sync_state.json")
    assert "material:m1:去重测试" not in reloaded._data["articles"]
    assert "mp.weixin.qq.com/s/abc" in reloaded._data["articles"]


def test_run_dedupe_with_urls_file(tmp_path: Path, monkeypatch):
    from wechat_exporter import pipeline

    monkeypatch.setattr(settings, "output_dir", tmp_path)
    links_file = tmp_path / "links.txt"
    links_file.write_text(
        "https://mp.weixin.qq.com/s/new1\n"
        "https://mp.weixin.qq.com/s/new1?scene=1\n", encoding="utf-8")

    merged_count, dup_count = pipeline.run_dedupe(urls_file=str(links_file))
    assert merged_count == 1  # 同一链接写两次也只算一篇
    assert dup_count == 1
    rows = list(csv.DictReader(
        (tmp_path / "index.csv").open(encoding="utf-8-sig")))
    assert rows[0]["来源通道"] == "article"
    assert rows[0]["状态"] == "待导出"


# ------------------------------------------------------------------ 导出编排
def test_export_metas_records_channels_in_state(tmp_path: Path, monkeypatch):
    from wechat_exporter import pipeline
    from wechat_exporter.parser import Article

    state = SyncState(tmp_path / "state.json")
    monkeypatch.setattr(pipeline, "export_article",
                        lambda article: [tmp_path / "x.docx"])
    monkeypatch.setattr(pipeline.time, "sleep", lambda *a: None)

    meta = _meta("多通道文", link="https://x/m", channels=["api", "official"])

    def to_article(m: dict) -> Article:
        return Article(title=m["title"], publish_time="2023-11-14", url=m["link"])

    pipeline._export_metas([meta], state, False, to_article)
    entry, _ = state.lookup(article_key(meta))
    assert entry["channels"] == ["api", "official"]


def test_article_channel_dedupes_urls_and_writes_index(tmp_path: Path,
                                                        monkeypatch):
    """通道 article：同一链接给两次只抓一次，导出后写统一索引。"""
    from wechat_exporter import pipeline
    from wechat_exporter.parser import Article

    monkeypatch.setattr(settings, "output_dir", tmp_path)
    monkeypatch.setattr(pipeline, "get_session", lambda auto_login: None)
    monkeypatch.setattr(pipeline.time, "sleep", lambda *a: None)

    fetched: list[str] = []

    class FakeFetcher:
        def fetch_article(self, url: str) -> str:
            fetched.append(url)
            return "<html></html>"

    monkeypatch.setattr(pipeline, "build_fetcher_from_session",
                        lambda session: FakeFetcher())
    monkeypatch.setattr(pipeline, "parse_article",
                        lambda html, url: Article(
                            title="直抓文", publish_time="2023-11-14 10:00",
                            url=url))
    monkeypatch.setattr(pipeline, "export_article",
                        lambda article: [tmp_path / "x.docx"])

    pipeline._run_article_channel([
        "https://mp.weixin.qq.com/s/dup?scene=1",
        "https://mp.weixin.qq.com/s/dup?srcid=2",
        "https://mp.weixin.qq.com/s/other",
    ])
    assert fetched == ["https://mp.weixin.qq.com/s/dup?scene=1",
                       "https://mp.weixin.qq.com/s/other"]
    rows = list(csv.DictReader(
        (tmp_path / "index.csv").open(encoding="utf-8-sig")))
    assert len(rows) == 2
    assert all(r["来源通道"] == "article" for r in rows)
    assert rows[0]["标题"] == "直抓文"
