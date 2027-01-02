# Dwechatword

微信公众号文章批量导出工具，支持导出为 **Word（.docx）/ PDF / Markdown（.md）** 三种格式。

项目采用**三通道**设计，面向「备份自有公众号内容」场景：

| 通道 | 说明 | 是否需要登录 | 适用场景 |
|---|---|---|---|
| **api** | 调用微信公众平台后台接口分页抓取 | 需扫码登录 | 批量导出本人公众号全部文章 |
| **article** | 直接抓取文章页 `mp.weixin.qq.com/s/xxx` | **免登录** | 按链接列表逐篇抓取，绕过后台接口频控 |
| **official** | 调用微信官方 API（素材接口）分页抓取 | AppID + AppSecret（无需扫码） | 个人订阅号用官方接口批量备份素材库里的图文 |

> **合规声明**：仅支持导出**自己拥有管理权限**的公众号文章（个人内容备份用途）。请遵守微信公众平台使用规范，控制抓取频率，勿用于抓取他人公众号或商业用途。

---

## 项目结构

```
Dwechatword/
├── main.py                     # 命令行入口（login / export / single / dedupe）
├── requirements.txt            # 依赖清单
├── .env.example                # 配置模板（复制为 .env 使用）
├── .gitignore
├── wechat_exporter/
│   ├── __init__.py
│   ├── config.py               # 全局配置（通道/格式/反爬参数）
│   ├── logger.py               # 日志（控制台 + 滚动文件）
│   ├── exceptions.py           # 异常体系（含反爬/抓取异常）
│   ├── login.py                # Playwright 扫码登录、会话持久化
│   ├── fetcher.py              # 通道 A：后台接口拉列表、分页、频控退避
│   ├── article_fetcher.py      # 通道 B：文章页直抓、反爬识别、重试
│   ├── official_client.py      # 通道 C：官方 API，access_token 管理与错误码翻译
│   ├── material_fetcher.py     # 通道 C：素材接口分页拉取、展开多图文
│   ├── parser.py               # 文章 HTML 解析、图片下载、结构化
│   ├── docx_writer.py          # Word 导出
│   ├── markdown_writer.py      # Markdown 导出
│   ├── pdf_writer.py           # PDF 导出（WeasyPrint）
│   ├── naming.py               # 第 4 周：导出命名、按月归档、同名序号
│   ├── images.py               # 第 4 周：图片内容哈希去重、封面图下载
│   ├── sync_state.py           # 增量同步状态（output/.sync_state.json）
│   ├── dedup.py                # 多通道去重合并、统一索引（output/index.csv）
│   └── pipeline.py             # 三通道 + 多格式编排
├── tests/
│   ├── test_smoke.py           # 冒烟测试（离线可跑）
│   ├── test_official.py        # 通道 C 离线测试（假会话模拟微信接口）
│   ├── test_sync_state.py      # 增量同步离线测试（状态文件与导出编排）
│   └── test_dedup.py           # 多通道去重合并离线测试（链接规范化/索引/补漏）
└── output/                     # 导出结果（运行时生成，不入库）
    ├── index.csv               # 统一索引（首次发表时间升序）
    ├── images.log              # 图片去重记录（第 4 周）
    ├── covers/                 # 文章封面图，按内容哈希命名（第 4 周）
    └── 2023-11/               # 按首次发表时间 YYYY-MM 归档（第 4 周）
        ├── 2023-11-15-标题.docx
        ├── 2023-11-15-标题.pdf
        └── 2023-11-15-标题-v1.0.md
```

## 主要第三方库

按用途归类，均为 `requirements.txt` 中已声明且代码中实际调用的库。

### 浏览器自动化与网络请求

| 库 | 在项目中做的事 | 为什么选它 |
|---|---|---|
| `playwright` | `login.py` 启动 Edge/Chromium 打开公众平台，人工扫码后从跳转 URL 提取 `token` 并持久化 cookies | 公众平台登录只有人机扫码一条路，Selenium 之外 Playwright 的等待与反检测更省心；下载 Chromium 失败时可直接用系统浏览器 |
| `requests` | 两套通道的 HTTP 请求：后台接口分页、文章页直抓、图片下载 | 会话对象（`Session`）复用 cookies 与连接，配合自定义请求头最简单直接；项目无需异步并发 |

### 页面解析

| 库 | 在项目中做的事 | 为什么选它 |
|---|---|---|
| `beautifulsoup4` | `parser.py` 用 CSS 选择器定位 `#activity-name`、`#publish_time`、`#js_content`，再深度优先遍历产出结构化内容块 | 面对微信不规则的手写 HTML，容错性远好于正则与严格 XML 解析，改版时改选择器即可 |
| `lxml` | 作为 BeautifulSoup 的底层解析器（`BeautifulSoup(html, "lxml")`） | 比内置 `html.parser` 快一个量级，大批量文章导出时差距明显 |

### 文档导出

| 库 | 在项目中做的事 | 为什么选它 |
|---|---|---|
| `python-docx` | `docx_writer.py` 生成 Word：标题、元信息灰字区、正文宋体小四与 1.5 倍行距、首行缩进、图片居中按页宽缩放 | 无需装 Office 即可写 `.docx`，对段落样式与图片布局的控制粒度足够 |
| `Pillow` | 插入 Word 前读取图片原始尺寸，按页宽等比缩放 | 事实上的 Python 图像处理标准库，本项目只用到读取尺寸这一最小能力 |
| `WeasyPrint` | `pdf_writer.py` 先渲染自包含 HTML（图片 base64 内联、声明中文字体）再转 PDF | 可直接复用 CSS 排版能力，中文字体与图片处理比 ReportLab 等方案省事；**可选依赖**，不导 PDF 可不装 |

### 配置

| 库 | 在项目中做的事 | 为什么选它 |
|---|---|---|
| `python-dotenv` | 读取 `.env` 中的 `MP_ACCOUNT_NAME`、间隔、重试等参数 | 账号与频率参数需要频繁调整，放 `.env` 比对命令行手工输入更友好，也避免把配置写进代码 |

## 实现原理

### 通道 A —— 后台接口批量导出（api）

1. **登录与采集**
   - `login.py` 用 Playwright 打开 `mp.weixin.qq.com`，人工扫码后从跳转 URL 提取 `token`，保存 cookies 到 `session.json`；后续运行直接复用登录态，失效时提示重新扫码。
   - `fetcher.py` 调用后台接口：
     - `/cgi-bin/searchbiz` —— 按公众号名称搜索，获取本人账号 `fakeid`；
     - `/cgi-bin/appmsg?action=list_ex` —— 以 `begin/count` 分页拉取文章列表，返回 `app_msg_list`（含 `title`、`link`、`create_time`、`digest`）与 `app_msg_cnt`（总数）。
2. **反爬与稳定性**
   - 翻页/单篇间隔加随机抖动（默认 10s/5s，可在 `.env` 调整）；
   - 触发频控（`ret=200013`）自动指数退避重试（默认 120s 起，最多 5 次）；
   - 登录态失效（`ret=200002/200003`）抛出明确异常提示重新扫码。

### 通道 B —— 文章页直抓（article）

针对「后台接口触发频控、token 失效」的痛点，新增**无需登录**的文章页直抓通道：

1. **抓取**
   - `article_fetcher.py` 以完整浏览器请求头（UA/Referer/Accept）直接请求 `mp.weixin.qq.com/s/xxx`；
   - 若存在 `session.json`，自动复用其 cookies 增强请求可信度；
   - 智能识别微信「环境异常 / 访问过于频繁」验证页与 HTTP 403，抛出 `AntiCrawlError`。
2. **反爬重试**
   - 网络错误与验证页分别处理，采用指数退避重试（默认 3 次，基础 3s）；
   - 单篇失败不影响整体，结束后汇总失败清单。

### 通道 C —— 官方 API 批量导出（official，个人订阅号首选）

个人订阅号调用发布接口（`freepublish/*`）会直接报 48001——微信自 2025 年 7 月起回收了个人主体账号的发布接口权限，仅企业主体已认证账号可用。本通道改走**素材管理接口**，用 AppID + AppSecret 换 access_token，不用扫码登录：

1. **凭证与探测**
   - `official_client.py` 用 `client_credential` 换取 access_token（2 小时有效，内存缓存，提前 5 分钟刷新；过期报 42001 时自动刷新重试一次）；
   - 启动先调 `get_materialcount` 做能力探测：报 48001 说明该号连素材接口也调不了，程序给出明确原因并建议改用通道 A，不会静默切换（切通道 A 需要扫码登录，不应在后台悄悄发生）。
2. **拉取**
   - `material_fetcher.py` 调 `batchget_material`（type=news，每页最多 20 篇）分页拉取素材库全部图文；
   - 一个 media_id 可能含多篇图文（多图文消息），会展开成多篇文章；列表里某篇正文为空时，用 `get_material` 按 media_id 补取一次。
3. **解析导出**：素材接口返回的 `content` 就是正文 HTML，套一层 `#js_content` 后复用同一套解析器与三种导出器。

**个人订阅号用通道 C 之前必须确认：**

- AppID / AppSecret：公众号后台 → 设置与开发 → 基本配置；调用方 IP 必须加进该页的 IP 白名单，否则报 61004；
- Token（令牌）是消息服务器校验用的，本功能不需要填；
- 只列出素材库里还存在的图文：已删除素材的已发布文章不在列表中，群发推送的历史文章也可能列不全，需要的请用通道 A/B 补齐；
- 官方接口按日限额（已发布列表类接口每天 100 次调用），文章多时请分多天跑，不要短时间内反复重试。

### 增量同步与断点续跑（通道 api / official）

批量导出（通道 api / official）默认走增量同步，状态记在 `output/.sync_state.json`：

- **跳过未变更**：按文章链接（素材接口多图文用 `media_id + 标题`）记录已导出的更新时间，下次只下新增和更新过的文章；
- **断点续跑**：每篇成功后立即写状态文件，中途断网、按 Ctrl+C 中断后，下次运行从断点继续，不用从头再来；
- **失败重试**：单篇失败不中断整体，跑完失败清单单独重试一次；仍失败的记入状态文件，下次运行自动再试；
- **强制全量**：`python main.py export --force` 忽略状态，全部重新导出。

通道 article 是按给定链接逐篇直抓，调用方每次显式指定链接，不适用增量跳过。

### 解析与多格式导出

- `parser.py` 抓取每篇文章 HTML，定位 `#activity-name`（标题）、`#publish_time`（时间）、`#js_content`（正文），深度优先遍历产出结构化内容块（段落/标题/引用/列表/图片）；图片取 `data-src`（微信懒加载属性）下载到本地缓存；封面地址取页面 `og:image`。
- 三种导出器共享同一套 `Article/Block` 结构：
  - **Word**：标题 → Heading 1，元信息 → 灰色小字区，封面图插在元信息区之后、正文之前，正文 → 宋体小四、1.5 倍行距、首行缩进，图片居中按页宽缩放；
  - **Markdown**：ATX 标题、引用块元信息、封面一行 `![封面](../covers/xxx.jpg)`、加粗/斜体行内样式、图片相对路径引用；
  - **PDF**：先渲染为自包含 HTML（封面与图片 base64 内联、中文字体声明），再由 WeasyPrint 转 PDF。
- 文件命名与归档（第 4 周，`wechat_exporter/naming.py`）：
  - **docx / pdf**：`首次发表时间-文章标题.<扩展名>`，如 `2023-11-15-标题.docx` / `2023-11-15-标题.pdf`，两版本同名仅后缀不同，**不带 `-版本号` 后缀**；时间取文章首次发表时间（`create_time` / 页面发布时间的日期部分，`YYYY-MM-DD`）；取不到时间时日期写 `unknown-date`；
  - **md**：命名保持现状不变（`日期-标题-vX.X.md`，版本号仍由 `DOC_VERSION` 控制）；
  - **同日同名**：一次导出运行内，第一篇保持原名，后面的依次加 `-01`、`-02` … 序号（如 `2023-11-15-标题-01.docx`），docx 与 pdf 取同一序号；跨运行重导同一篇文章会覆盖同名旧文件，不会无限产生序号；
  - **按月归档**：三种格式都按首次发表时间进 `YYYY-MM/` 子目录（如 `output/2023-11/…`），取不到时间时进 `unknown/`。
- 封面图（第 4 周，`wechat_exporter/images.py`）：导出时下载文章封面图，存到输出目录下的统一 `covers/` 目录，文件名按图片内容 SHA-256 命名（同一封面多篇文章共用只存一份）；docx/pdf/md 各自引用该封面文件；无封面或下载失败时不报错，照常导出正文。官方通道（素材接口）的元数据里没有封面地址（只有 thumb_media_id，取图需另调官方接口），该通道暂无封面。
- 图片去重（第 4 周）：正文图片下载时先按规范化 URL 做运行内缓存（同一 URL 不重复下载），再按下载到的字节内容算 SHA-256，不同 URL 但内容相同的图片也只存一份（存 `.image_cache/<sha256>.<ext>`）；去重命中记入 `output/images.log`（一行一条，含首次来源 URL）。

---

## 快速开始

```bash
# 1. 安装依赖
pip install -r requirements.txt
playwright install chromium   # 若下载失败，代码会自动使用系统已安装的 Edge/Chrome

# 2. 配置
copy .env.example .env    # 编辑 MP_ACCOUNT_NAME 为你的公众号名称

# 3a. 通道 A：批量导出（需登录）
python main.py login        # 首次扫码登录
python main.py export       # 导出全部文章

# 3b. 通道 B：文章页直抓（免登录）
python main.py single https://mp.weixin.qq.com/s/xxxxx          # 单篇
python main.py export --channel article --urls <链接1> <链接2>   # 多篇
python main.py export --channel article --urls-file links.txt    # 从文件读取

# 3c. 通道 C：官方 API 批量导出（个人订阅号，免扫码）
# 先在 .env 里填 MP_APPID / MP_APPSECRET，并把本机出口 IP 加进公众号后台的 IP 白名单
python main.py export --channel official   # 导出素材库全部图文
python main.py export --channel official --force   # 忽略增量状态，全量重导

# 4. 多通道去重合并（离线，不登录不联网）
python main.py dedupe                # 整理本地状态文件与统一索引 output/index.csv
python main.py dedupe --urls-file links.txt   # 另加一组链接参与合并（补漏）
```

每次 `export` 都会自动做多通道去重并生成统一索引 `output/index.csv`
（首次发表时间、标题、链接、来源通道、media_id、更新时间、本地文件、状态、
封面文件、docx 文件、pdf 文件、归档月份，按首次发表时间升序）；
本地文件列记的是相对输出根目录的路径（含 `YYYY-MM/` 归档子目录）；
同一篇文章在三个通道都出现过时只留一份，来源通道列记为 `api+official`，
被去重掉的重复项记入 `output/dedup.log`。去重规则：先按规范化链接
（统一 http/https、去掉 tracking 参数与尾部斜杠），再用标题 + 首次发表时间
做二次判定（仅链接缺失时，标题相同但内容不同的文章不会被误删）。

## 常用配置（.env）

| 配置项 | 默认 | 说明 |
|---|---|---|
| `MP_ACCOUNT_NAME` | - | 公众号名称（通道 api 必填） |
| `CHANNEL` | api | `api`=后台接口；`article`=文章页直抓；`official`=官方 API |
| `MP_APPID` | - | 公众号 AppID（通道 official 必填） |
| `MP_APPSECRET` | - | 公众号 AppSecret（通道 official 必填，等同密码，绝不提交） |
| `OFFICIAL_PAGE_SIZE` | 20 | 官方接口每页条数（素材接口上限 20） |
| `OFFICIAL_INTERVAL` | 1 | 官方接口翻页间隔秒 |
| `EXPORT_FORMATS` | word,pdf,md | 导出格式，逗号分隔，任意组合 |
| `PAGE_SIZE` | 5 | 每页文章数（平台上限 5） |
| `MAX_PAGES` | 0 | 最大页数，0=抓完为止 |
| `PAGE_INTERVAL` | 10 | 翻页基础间隔秒（+随机抖动） |
| `RATE_LIMIT_WAIT` | 120 | 频控退避基础等待秒 |
| `ARTICLE_INTERVAL` | 5 | 单篇抓取间隔秒 |
| `ARTICLE_TIMEOUT` | 30 | 文章页抓取超时秒 |
| `ARTICLE_RETRIES` | 3 | 直抓失败/触发验证的重试次数 |
| `ARTICLE_RETRY_WAIT` | 3 | 重试退避基础秒（指数递增） |
| `DOC_VERSION` | v1.0 | 文件名版本号，**第 4 周起仅 md 文件名使用**（docx / pdf 已去掉版本号后缀） |

## 测试要点（自有账号实测清单）

- [ ] `python main.py login`：浏览器弹出二维码，扫码后提示"登录成功"，`session.json` 生成且包含 `token` 与 `cookies`。
- [ ] 会话复用：再次运行 `export` 不重新扫码直接开始采集。
- [ ] 列表分页：文章数 > 5 时正确翻页，`output/index.csv` 行数与后台文章总数一致。
- [ ] 内容完整性：抽查 docx/md/pdf —— 标题、发布时间、正文段落、加粗/斜体、图片位置均正常；图片缺失不报错中断。
- [ ] 通道 B：`python main.py single <文章链接>` 免登录直抓，生成三种格式文件；构造验证页场景确认抛出明确的反爬提示。
- [ ] 通道 C：`python main.py export --channel official`，素材库文章数与 `output/index.csv` 行数一致；抽查正文、图片、发布时间正常。
- [ ] 通道 C 权限：个人订阅号调 `freepublish` 应报 48001（本通道不用该接口）；素材接口若也报 48001，确认程序给出回退建议而非崩溃。
- [ ] 去重合并：同一篇文章在三通道出现时 `output/index.csv` 只留一行，来源通道列为 `api+official`；`python main.py dedupe` 离线重写索引与去重日志。
- [ ] 增量同步：同一通道连跑两次，第二次应跳过全部未变更文章（日志显示跳过篇数与第一次导出篇数一致）；改一篇文章后重跑，只重导那一篇；`--force` 全量重导。
- [ ] 断点续跑：导出中途按 Ctrl+C 中断，再跑一次应从断点继续，不重复导出已成功的文章。
- [ ] 导出质量（第 4 周）：抽查 docx/pdf 文件名为 `2023-11-15-标题.docx` / `.pdf`（无 `-v1.0` 后缀），md 仍为 `2023-11-15-标题-v1.0.md`；三种格式都在 `output/<YYYY-MM>/` 子目录下；同日同名两篇文章第二篇带 `-01`；有封面的文章 docx/pdf/md 里能看到封面，无封面的文章不报错；`output/index.csv` 新增封面文件、docx 文件、pdf 文件、归档月份四列；重复图片只存一份，`output/images.log` 有去重记录。
- [ ] 离线测试：`pytest tests/ -v` 全部通过（含新增的 `test_export_quality.py`）。
- [ ] 反爬：将 `PAGE_INTERVAL` 调小制造频控，确认触发 `ret=200013` 后自动等待重试而非崩溃。
- [ ] 登录态过期：删除 `session.json` 后运行，确认报错明确提示重新扫码。
- [ ] 异常文章：删除/违规文章链接失效时，记录失败清单并继续导出其余文章。
- [ ] 离线冒烟测试：`pytest tests/ -v` 全部通过。

## 常见问题

**Q：运行 `export` 一直报 `ret=200013` 频控怎么办？**
- 代码会自动指数退避重试 5 次，若仍失败需冷却 1~24 小时后再试。
- 降低频率：将 `PAGE_INTERVAL` 调到 15、`RATE_LIMIT_WAIT` 调到 180 以上。
- 改用**通道 B**：`python main.py export --channel article --urls ...`，直接抓文章页，绕过后台接口频控。

**Q：通道 B 抓取报「检测到验证/异常页面」？**
- 说明当前 IP 触发了微信文章页反爬。等待一段时间、降低 `ARTICLE_INTERVAL`，或复用已登录的 `session.json`（通道 B 会自动加载 cookies）。

**Q：通道 C 报 48001 / 61004 怎么办？**
- 48001：该账号无此接口权限。个人订阅号调发布接口一定会报 48001，本通道不用发布接口；如果素材接口也报 48001，说明该号连素材接口权限也被回收，改用通道 A（`python main.py export`，先扫码登录）。
- 61004：调用方 IP 不在白名单。到公众号后台「设置与开发 → 基本配置 → IP 白名单」添加本机出口 IP（注意是出口公网 IP，不是 127.0.0.1）。
- 40001：AppSecret 无效；40013：AppID 无效。请到同一页重新核对，不要把 Secret 贴到 issue 或群里。

**Q：通道 C 导出的文章比后台看到的少？**
- 通道 C 只列素材库里还存在的图文：已删除素材的已发布文章、以及部分群发推送的历史文章不在列表中。缺的篇目请用通道 A（后台接口）或通道 B（按链接直抓）补齐。

**Q：PDF 导出报「未安装 WeasyPrint」？**
- 执行 `pip install weasyprint`（Windows 需额外安装 GTK 运行时，见 WeasyPrint 官方文档）；或注释 `requirements.txt` 中该行、将 `EXPORT_FORMATS` 改为 `word,md` 跳过 PDF。

**Q：`playwright install chromium` 下载失败怎么办？**
- 保持系统 Edge/Chrome 为最新版即可，`login.py` 已优先调用系统浏览器，无需强制下载 Chromium。

## 免责声明

本项目仅供个人备份自有公众号内容使用。请勿用于抓取他人公众号、绕过平台限制或任何商业用途；使用产生的账号风险由使用者自行承担。

## 贡献

欢迎提交 Issue 与 Pull Request。参与前请阅读[贡献指南](CONTRIBUTING.md)与[行为准则](CODE_OF_CONDUCT.md)。

## 致谢

本项目功能与思路参考了开源项目 [qiye45/wechatDownload](https://github.com/qiye45/wechatDownload)（微信公众号文章批量下载工具），特此感谢原作者 **qiye45（长风）** 的开源贡献与思路启发。本项目的文章页直抓通道与多格式导出在此思路上重新实现。

## 鸣谢（Acknowledgments）

感谢以下开源项目与开发者（图标均取自官方站点 / CDN）：

<table>
  <tr>
    <td align="center" width="140">
      <a href="https://github.com/qiye45">
        <img src="https://github.com/qiye45.png?size=120" width="64" height="64" alt="qiye45" /><br />
        <sub><b>qiye45（长风）</b></sub>
      </a>
      <br />
      <sub><a href="https://github.com/qiye45/wechatDownload">wechatDownload</a> 作者</sub>
    </td>
    <td align="center" width="140">
      <a href="https://www.jetbrains.com/idea/">
        <img src="https://resources.jetbrains.com/storage/products/intellij-idea/img/meta/intellij-idea_logo_300x300.png" width="64" height="64" alt="IntelliJ IDEA" /><br />
        <sub><b>IntelliJ IDEA</b></sub>
      </a>
      <br />
      <sub>JetBrains 出品</sub>
    </td>
    <td align="center" width="140">
      <a href="https://www.jetbrains.com/pycharm/">
        <img src="https://resources.jetbrains.com/storage/products/pycharm/img/meta/pycharm_logo_300x300.png" width="64" height="64" alt="PyCharm" /><br />
        <sub><b>PyCharm</b></sub>
      </a>
      <br />
      <sub>JetBrains 出品</sub>
    </td>
  </tr>
</table>

| 项目 / 库 | 贡献 | 许可证 |
|---|---|---|
| [qiye45/wechatDownload](https://github.com/qiye45/wechatDownload) | 思路来源：文章抓取的整体流程与参数设计 | _（待补充：原仓库 LICENSE 未在本项目内核验，使用前请自行确认）_ |
| [Playwright](https://github.com/microsoft/playwright) | 扫码登录与会话持久化 | Apache-2.0 |
| [requests](https://github.com/psf/requests) | 所有 HTTP 请求 | Apache-2.0 |
| [Beautiful Soup 4](https://www.crummy.com/software/BeautifulSoup/) | 文章 HTML 解析 | MIT |
| [lxml](https://lxml.de/) | 高性能底层解析器 | BSD-3-Clause |
| [python-docx](https://github.com/python-openxml/python-docx) | Word 导出 | MIT |
| [Pillow](https://python-pillow.org/) | 读取图片尺寸用于排版 | HPND |
| [WeasyPrint](https://weasyprint.org/) | HTML → PDF 渲染（可选依赖） | BSD-3-Clause |
| [python-dotenv](https://github.com/theskumar/python-dotenv) | `.env` 配置加载 | BSD-3-Clause |
| [JetBrains](https://www.jetbrains.com/) | 提供 IntelliJ IDEA / PyCharm 等开发工具 | 商业授权（开源项目可申请免费许可证） |

> 贡献者名单：_（待补充，欢迎在 PR 中署名）_

## License

[MIT](./LICENSE) © leipengic
