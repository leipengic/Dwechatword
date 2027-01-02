"""增量同步（第 2 周）离线测试：不联网，验证状态文件与导出编排逻辑。"""

from __future__ import annotations

from pathlib import Path

import pytest

from wechat_exporter.parser import Article
from wechat_exporter.sync_state import SyncState, article_key, article_time


def _meta(title: str, link: str = "", update_time: int = 1700000100,
          media_id: str = "") -> dict:
    return {"title": title, "link": link, "update_time": update_time,
            "create_time": update_time, "media_id": media_id}


# ------------------------------------------------------------------ key/time
def test_article_key_prefers_link():
    # 第 3 周起 key 用规范化链接（不带协议头，tracking 参数已去掉）
    assert article_key(_meta("A", link="https://mp.weixin.qq.com/s/abc")) == \
        "mp.weixin.qq.com/s/abc"


def test_article_key_falls_back_to_media_id():
    assert article_key(_meta("多图文第二篇", media_id="m1")) == \
        "material:m1:多图文第二篇"


def test_article_time_prefers_update_time():
    m = _meta("A")
    m["create_time"] = 1600000000
    assert article_time(m) == 1700000100


def test_article_time_unknown_is_zero():
    assert article_time({"title": "A"}) == 0


# ------------------------------------------------------------------ SyncState
def test_state_roundtrip_and_skip(tmp_path: Path):
    state = SyncState(tmp_path / "state.json")
    key = article_key(_meta("A", link="https://x/1"))
    assert not state.is_up_to_date(key, 1700000100)
    state.mark_exported(key, "A", 1700000100, ["2023-11-15-A-v1.0.docx"])

    reloaded = SyncState(tmp_path / "state.json")
    assert reloaded.is_up_to_date(key, 1700000100)      # 同一时间：跳过
    assert reloaded.is_up_to_date(key, 1600000000)      # 更旧：跳过
    assert not reloaded.is_up_to_date(key, 1700000200)  # 更新了：重导
    assert not reloaded.is_up_to_date(key, 0)           # 时间未知：重导


def test_state_failed_then_exported_clears_failed(tmp_path: Path):
    state = SyncState(tmp_path / "state.json")
    key = article_key(_meta("B", link="https://x/2"))
    state.mark_failed(key, "B", "网络超时")
    assert not state.is_up_to_date(key, 1700000100)
    assert key in state.get_failed()
    state.mark_exported(key, "B", 1700000100, ["f.docx"])
    assert key not in state.get_failed()
    assert state.is_up_to_date(key, 1700000100)


def test_corrupt_state_file_loads_empty(tmp_path: Path):
    bad = tmp_path / "state.json"
    bad.write_text("{not json", encoding="utf-8")
    state = SyncState(bad)
    assert not state.is_up_to_date("anything", 1700000100)


# ------------------------------------------------------------------ _export_metas
def test_export_metas_skip_retry_and_resume(tmp_path: Path, monkeypatch):
    from wechat_exporter import pipeline

    state = SyncState(tmp_path / "state.json")
    done_key = article_key(_meta("已导出", link="https://x/done"))
    state.mark_exported(done_key, "已导出", 1700000100, ["done.docx"])

    # 伪造导出器：第一篇跳过（状态已有），第二篇成功，第三篇第一次失败、重试成功
    attempts: dict[str, int] = {}

    def fake_export(article: Article) -> list[Path]:
        attempts[article.title] = attempts.get(article.title, 0) + 1
        if article.title == "会失败一次" and attempts[article.title] == 1:
            raise RuntimeError("模拟失败")
        return [tmp_path / f"{article.title}.docx"]

    monkeypatch.setattr(pipeline, "export_article", fake_export)
    monkeypatch.setattr(pipeline.time, "sleep", lambda *a: None)

    metas = [
        _meta("已导出", link="https://x/done"),
        _meta("新文章", link="https://x/new"),
        _meta("会失败一次", link="https://x/flaky"),
        _meta("已更新", link="https://x/updated", update_time=1700000200),
    ]
    # “已更新”之前按旧时间导出过，现在时间变新了，应重导
    state.mark_exported(article_key(_meta("已更新", link="https://x/updated")),
                        "已更新", 1700000100, ["old.docx"])

    def to_article(meta: dict) -> Article:
        return Article(title=meta["title"], publish_time="2023-11-15",
                       url=meta["link"])

    exported, failed, skipped = pipeline._export_metas(metas, state, False,
                                                       to_article)
    assert skipped == 1                      # 只有“已导出”被跳过
    assert failed == []                      # 重试后全部成功
    assert len(exported) == 3
    assert attempts["会失败一次"] == 2        # 失败后单独重试了一次
    assert attempts.get("已导出") is None     # 跳过的文章根本没进导出器
    # 断点续跑：状态文件里应有新导出的三篇
    reloaded = SyncState(tmp_path / "state.json")
    for m in metas[1:]:
        assert reloaded.is_up_to_date(article_key(m), article_time(m))


def test_export_metas_force_ignores_state(tmp_path: Path, monkeypatch):
    from wechat_exporter import pipeline

    state = SyncState(tmp_path / "state.json")
    meta = _meta("旧文章", link="https://x/old")
    state.mark_exported(article_key(meta), "旧文章", 1700000100, ["old.docx"])

    calls: list[str] = []
    monkeypatch.setattr(
        pipeline, "export_article",
        lambda article: calls.append(article.title) or [tmp_path / "x.docx"])
    monkeypatch.setattr(pipeline.time, "sleep", lambda *a: None)

    def to_article(m: dict) -> Article:
        return Article(title=m["title"], publish_time="2023-11-15", url=m["link"])

    _, failed, skipped = pipeline._export_metas([meta], state, True, to_article)
    assert skipped == 0 and failed == []
    assert calls == ["旧文章"]


def test_export_metas_retry_still_fails_recorded(tmp_path: Path, monkeypatch):
    from wechat_exporter import pipeline

    state = SyncState(tmp_path / "state.json")
    monkeypatch.setattr(pipeline, "export_article",
                        lambda article: (_ for _ in ()).throw(RuntimeError("一直失败")))
    monkeypatch.setattr(pipeline.time, "sleep", lambda *a: None)

    meta = _meta("坏文章", link="https://x/bad")

    def to_article(m: dict) -> Article:
        return Article(title=m["title"], publish_time="2023-11-15", url=m["link"])

    exported, failed, skipped = pipeline._export_metas([meta], state, False,
                                                       to_article)
    assert exported == [] and failed == ["坏文章"] and skipped == 0
    assert article_key(meta) in state.get_failed()
