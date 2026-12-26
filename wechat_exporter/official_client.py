"""官方 API 客户端：用 AppID + AppSecret 换 access_token，调用素材管理接口。

适用范围（个人订阅号先看这里）：
  - 素材接口（batchget_material / get_material / get_materialcount）：
    历史上对未认证订阅号开放，第三方平台也可代调；2025 年 7 月的权限回收
    主要针对发布类接口，素材接口是否仍可用需实测——本模块启动时先做
    能力探测，调不通会报明确的 48001 并给出回退建议。
  - 发布接口（freepublish/*）：仅企业主体已认证账号可用，个人订阅号
    调用直接报 48001，本通道不用它。

凭证安全：
  - AppID / AppSecret 只从 .env 读取，绝不写进代码、不打进日志；
  - access_token 只缓存在内存里（2 小时有效，留 5 分钟余量），不落盘。
"""

from __future__ import annotations

import logging
import time
from typing import Any

import requests

from .exceptions import OfficialAPIError

logger = logging.getLogger("dwechatword.official_client")

API_BASE = "https://api.weixin.qq.com"

# access_token 有效期 2 小时，提前 5 分钟视为过期，避免临界点调用失败
TOKEN_SAFETY_MARGIN = 300


class OfficialClient:
    """微信公众平台官方 API 客户端（client_credential 模式）。"""

    def __init__(self, appid: str, appsecret: str,
                 session: requests.Session | None = None) -> None:
        if not appid or not appsecret:
            raise OfficialAPIError(
                40013, "未配置 MP_APPID / MP_APPSECRET，"
                "请复制 .env.example 为 .env 并填写（公众号后台 → 设置与开发 → 基本配置）")
        self.appid = appid
        self._appsecret = appsecret
        self.session = session or requests.Session()
        self._token: str | None = None
        self._token_expires_at: float = 0

    # ------------------------------------------------------------------ token
    def get_access_token(self, force: bool = False) -> str:
        """获取 access_token，内存缓存，未过期直接复用。"""
        if (not force and self._token
                and time.time() < self._token_expires_at):
            return self._token
        resp = self.session.get(
            f"{API_BASE}/cgi-bin/token",
            params={"grant_type": "client_credential",
                    "appid": self.appid, "secret": self._appsecret},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        self._raise_for_errcode(data, "换取 access_token")
        token = data.get("access_token", "")
        expires_in = int(data.get("expires_in", 7200))
        self._token = token
        self._token_expires_at = time.time() + max(expires_in - TOKEN_SAFETY_MARGIN, 60)
        logger.info("access_token 获取成功，有效期约 %s 秒", expires_in)
        return token

    # ------------------------------------------------------------------ 请求
    @staticmethod
    def _raise_for_errcode(data: dict[str, Any], action: str) -> None:
        errcode = int(data.get("errcode", 0))
        if errcode != 0:
            logger.error("%s失败：errcode=%s errmsg=%s",
                         action, errcode, data.get("errmsg", ""))
            raise OfficialAPIError(errcode, str(data.get("errmsg", "")))

    def _request(self, method: str, path: str,
                 payload: dict[str, Any] | None = None,
                 _retried: bool = False) -> dict[str, Any]:
        """带 access_token 的官方 API 请求；token 过期自动刷新重试一次。"""
        token = self.get_access_token()
        url = f"{API_BASE}{path}"
        params = {"access_token": token}
        if method == "GET":
            resp = self.session.get(url, params=params, timeout=20)
        else:
            resp = self.session.post(url, params=params, json=payload or {},
                                     timeout=20)
        resp.raise_for_status()
        data = resp.json()
        errcode = int(data.get("errcode", 0))
        if errcode == 42001 and not _retried:
            # access_token 超时：强制刷新一次后重试
            logger.warning("access_token 已超时，刷新后重试")
            self.get_access_token(force=True)
            return self._request(method, path, payload, _retried=True)
        self._raise_for_errcode(data, f"调用 {path}")
        return data

    # ------------------------------------------------------------------ 素材
    def get_materialcount(self) -> dict[str, int]:
        """获取永久素材总数（顺带做能力探测：个人号调不通会报 48001）。"""
        data = self._request("GET", "/cgi-bin/material/get_materialcount")
        return {
            "voice_count": int(data.get("voice_count", 0)),
            "video_count": int(data.get("video_count", 0)),
            "image_count": int(data.get("image_count", 0)),
            "news_count": int(data.get("news_count", 0)),
        }

    def batchget_material(self, offset: int, count: int) -> dict[str, Any]:
        """分页获取永久素材列表。type=news 时返回图文素材（含正文 HTML）。"""
        return self._request("POST", "/cgi-bin/material/batchget_material", {
            "type": "news",
            "offset": offset,
            "count": max(1, min(count, 20)),
        })

    def get_material(self, media_id: str) -> dict[str, Any]:
        """按 media_id 获取单条永久素材（列表里正文为空时用它补取）。"""
        return self._request("POST", "/cgi-bin/material/get_material",
                             {"media_id": media_id})
