"""自定义异常体系。"""


class WeChatExporterError(Exception):
    """项目基础异常。"""


class LoginError(WeChatExporterError):
    """登录失败或扫码超时。"""


class SessionExpiredError(WeChatExporterError):
    """登录态失效，需要重新扫码。"""


class RateLimitError(WeChatExporterError):
    """触发微信公众平台频控。"""


class ParseError(WeChatExporterError):
    """文章内容解析失败。"""


class AntiCrawlError(WeChatExporterError):
    """文章页触发反爬验证（如环境异常/访问过于频繁），需降低频率或稍后重试。"""


class FetchError(WeChatExporterError):
    """文章页抓取失败（网络错误、链接失效、被拦截等）。"""


class OfficialAPIError(WeChatExporterError):
    """微信公众平台官方 API 调用失败，携带微信返回的错误码。"""

    def __init__(self, errcode: int, errmsg: str = "") -> None:
        self.errcode = errcode
        self.errmsg = errmsg
        hint = _official_errmsg(errcode)
        detail = f"{errmsg}（{hint}）" if errmsg else hint
        super().__init__(f"微信官方 API 错误 {errcode}：{detail}")


def _official_errmsg(errcode: int) -> str:
    """把常见微信官方 API 错误码翻译成人话。"""
    return {
        40001: "AppSecret 无效，或 AppID 与 AppSecret 不匹配，请检查 .env 中的 MP_APPID / MP_APPSECRET",
        40013: "AppID 无效，请检查 .env 中的 MP_APPID",
        40164: "调用方 IP 不在白名单，请到公众号后台「设置与开发 → 基本配置 → IP 白名单」添加本机出口 IP",
        61004: "调用方 IP 不在白名单，请到公众号后台「设置与开发 → 基本配置 → IP 白名单」添加本机出口 IP",
        42001: "access_token 已超时（客户端会自动刷新一次）",
        45009: "接口调用超过当日限额，请明日再试",
        48001: "该账号无此接口权限：个人订阅号（未认证）无法调用发布接口；"
               "若素材接口也报 48001，说明该号连素材接口权限也被回收，"
               "请改用通道 api（扫码登录后台接口）",
    }.get(errcode, "未知错误，请查微信公众平台官方文档的全局返回码说明")
