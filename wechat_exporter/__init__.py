"""Dwechatword —— 微信公众号文章批量导出（Word / PDF / Markdown）。

支持三通道：
  - api：后台接口批量导出（需登录，仅本人公众号）；
  - article：文章页直抓导出（免登录，绕过后台接口频控）。
  - official：官方 API 批量导出（AppID + AppSecret，个人订阅号走素材接口）。
"""

__version__ = "2.1.0"
