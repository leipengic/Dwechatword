"""官方 API 通道（通道 C）离线测试：不联网，用假会话模拟微信接口返回。"""

from __future__ import annotations

import pytest

from wechat_exporter.exceptions import OfficialAPIError
from wechat_exporter.material_fetcher import collect_material_articles
from wechat_exporter.official_client import OfficialClient


class FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class FakeSession:
    """按调用顺序返回预设响应；记录调用次数供断言。"""

    def __init__(self, responses: list[dict]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, str]] = []

    def get(self, url: str, **kwargs) -> FakeResponse:
        self.calls.append(("GET", url))
        return FakeResponse(self._responses.pop(0))

    def post(self, url: str, **kwargs) -> FakeResponse:
        self.calls.append(("POST", url))
        return FakeResponse(self._responses.pop(0))


def _token_ok() -> dict:
    return {"access_token": "TOKEN123", "expires_in": 7200}


def _batchget_page(total: int, items: list[dict]) -> dict:
    return {"total_count": total, "item_count": len(items), "item": items}


def _news_media(media_id: str, news: list[dict]) -> dict:
    return {"media_id": media_id,
            "content": {"news_item": news, "create_time": 1700000000,
                        "update_time": 1700000100},
            "update_time": 1700000100}


def _news(title: str, content: str) -> dict:
    return {"title": title, "author": "作者", "digest": "摘要",
            "content": content, "url": f"https://mp.weixin.qq.com/s/{title}",
            "thumb_media_id": "thumb1", "update_time": 1700000100}


# ------------------------------------------------------------------ token
def test_token_cached():
    sess = FakeSession([_token_ok()])
    client = OfficialClient("appid", "secret", session=sess)
    assert client.get_access_token() == "TOKEN123"
    assert client.get_access_token() == "TOKEN123"
    assert len(sess.calls) == 1  # 第二次命中内存缓存，不再请求


def test_missing_credentials():
    with pytest.raises(OfficialAPIError) as e:
        OfficialClient("", "")
    assert e.value.errcode == 40013


def test_token_61004_mentions_ip_whitelist():
    sess = FakeSession([{"errcode": 61004, "errmsg": "invalid ip"}])
    client = OfficialClient("appid", "secret", session=sess)
    with pytest.raises(OfficialAPIError) as e:
        client.get_access_token()
    assert e.value.errcode == 61004
    assert "IP 白名单" in str(e.value)


# ------------------------------------------------------------------ 分页与展开
def test_batchget_pagination_and_multi_news(monkeypatch):
    from wechat_exporter.config import settings
    monkeypatch.setattr(settings, "max_pages", 0)
    monkeypatch.setattr(settings, "official_page_size", 20)
    monkeypatch.setattr(settings, "official_interval", 0)

    page1 = _batchget_page(3, [
        _news_media("m1", [_news("第一篇", "<p>正文一</p>"),
                          _news("第二篇", "<p>正文二</p>")]),
        _news_media("m2", [_news("第三篇", "<p>正文三</p>")]),
    ])
    page2 = _batchget_page(3, [])
    sess = FakeSession([_token_ok(), page1, page2])
    client = OfficialClient("appid", "secret", session=sess)
    metas = collect_material_articles(client)
    assert [m["title"] for m in metas] == ["第一篇", "第二篇", "第三篇"]
    assert metas[0]["media_id"] == "m1" and metas[2]["media_id"] == "m2"
    assert metas[0]["content_html"] == "<p>正文一</p>"
    assert metas[0]["create_time"] == 1700000100


def test_empty_content_fallback_get_material(monkeypatch):
    from wechat_exporter.config import settings
    monkeypatch.setattr(settings, "max_pages", 0)
    monkeypatch.setattr(settings, "official_page_size", 20)
    monkeypatch.setattr(settings, "official_interval", 0)

    page1 = _batchget_page(1, [_news_media("m9", [_news("空正文", "")])])
    full = {"news_item": [_news("空正文", "<p>补取到的正文</p>")],
            "create_time": 1700000000, "update_time": 1700000100}
    sess = FakeSession([_token_ok(), page1, full])
    client = OfficialClient("appid", "secret", session=sess)
    metas = collect_material_articles(client)
    assert len(metas) == 1
    assert metas[0]["content_html"] == "<p>补取到的正文</p>"
    assert any("get_material" in url for _, url in sess.calls)


def test_token_expired_42001_auto_refresh(monkeypatch):
    from wechat_exporter.config import settings
    monkeypatch.setattr(settings, "max_pages", 0)
    monkeypatch.setattr(settings, "official_page_size", 20)
    monkeypatch.setattr(settings, "official_interval", 0)

    page = _batchget_page(1, [_news_media("m1", [_news("一篇", "<p>x</p>")])])
    sess = FakeSession([
        _token_ok(),
        {"errcode": 42001, "errmsg": "access_token expired"},
        _token_ok(),  # 刷新后的新 token
        page,
    ])
    client = OfficialClient("appid", "secret", session=sess)
    metas = collect_material_articles(client)
    assert [m["title"] for m in metas] == ["一篇"]
    token_calls = [u for m, u in sess.calls if "cgi-bin/token" in u]
    assert len(token_calls) == 2  # 首次 + 过期刷新


# ------------------------------------------------------------------ 权限错误
def test_probe_48001_message():
    sess = FakeSession([_token_ok(),
                        {"errcode": 48001, "errmsg": "api unauthorized"}])
    client = OfficialClient("appid", "secret", session=sess)
    with pytest.raises(OfficialAPIError) as e:
        client.get_materialcount()
    assert e.value.errcode == 48001
    assert "个人订阅号" in str(e.value)


# ------------------------------------------------------------------ 解析复用
def test_parse_api_content():
    from datetime import datetime
    from wechat_exporter.parser import parse_article
    content = "<p>正文第一段</p><h2>小标题</h2><p>第二段文字</p>"
    html = f'<html><body><div id="js_content">{content}</div></body></html>'
    art = parse_article(html, url="https://mp.weixin.qq.com/s/test",
                        title_hint="API 来的标题",
                        publish_time_hint=1700000100,
                        digest_hint="摘要")
    assert art.title == "API 来的标题"
    assert art.publish_time == datetime.fromtimestamp(1700000100).strftime("%Y-%m-%d %H:%M")
    assert [b.type for b in art.blocks] == ["paragraph", "heading", "paragraph"]
