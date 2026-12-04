<div align="center">
  <img src="assets/email-management-logo.svg" width="92" height="92" alt="Email Management Logo" />
  <h1>Email Management</h1>
  <p><strong>本地优先的多账号邮箱统一管理、批量验活与极速收件工作台</strong></p>
  <p>
    <img src="https://img.shields.io/badge/version-3.0.4-0284c7?style=flat-square" alt="Version 3.0.4" />
    <img src="https://img.shields.io/badge/python-3.11%2B-0ea5e9?style=flat-square" alt="Python 3.11+" />
    <img src="https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Docker-38bdf8?style=flat-square" alt="Platforms" />
    <img src="https://img.shields.io/badge/storage-Local%20SQLite-10b981?style=flat-square" alt="Local SQLite" />
  </p>
  <p>
    提供 <strong>Web 控制台</strong>、<strong>Windows 托盘桌面版（单文件 EXE）</strong>、<strong>Docker 部署</strong> 与 <strong>Chrome / Edge 侧边栏扩展</strong>，面向自己持有或获得明确授权的邮箱账号。
  </p>
</div>

---

## 目录

- [核心亮点](#核心亮点)
- [功能全景](#功能全景)
- [快速开始](#快速开始)
  - [方式一：Windows 桌面版（开箱即用）](#方式一windows-桌面版开箱即用)
  - [方式二：从源码运行](#方式二从源码运行)
  - [方式三：Docker / Docker Compose](#方式三docker--docker-compose)
  - [浏览器扩展](#浏览器扩展)
- [账号导入格式](#账号导入格式)
- [收件提速与本地缓存机制](#收件提速与本地缓存机制)
- [环境配置](#环境配置)
- [数据存储、备份与安全](#数据存储备份与安全)
- [目录结构](#目录结构)
- [开发、测试与打包](#开发测试与打包)
- [相关文档与致谢](#相关文档与致谢)

---

## 核心亮点

- **极昼冰晶液态玻璃工作台（浅色 / 深色双主题）**
  - 双层顶部悬浮导航舱 + 横向分组胶囊条，支持多级子分组与「全部分组」树形搜索浮层，海量分组一键秒切。
  - 右侧沉浸式阅读区集成 **选中账号护照条**（一键复制邮箱、单号验活、免弹窗快捷打标）、**最新 3 封横向邮件胶片条** 与 **自动识别一次性验证码岛**（支持一键复制并同步显示到左侧账号卡片）。
  - 账号卡片右侧独立纵向快捷栏（置顶 / 复制 / 编辑）与上下文全宽批量操作浮层，零遮挡、零透字。
  - 内置命令面板（`Ctrl+K`）与高效键盘快捷键（`G` 全部分组、`↑ / ↓` 切换邮件、`R` 刷新收件、`/` 筛邮件）。
- **聚焦最新 30 条与多级极速收信**
  - 主工作台、本地保留缓存、共享链接与临时邮箱统一聚焦拉取 **最新 30 条邮件**，自动打开最新一封，专注高效查收验证码与重要信件。
  - 集成 `access_token` 进程级缓存 + Singleflight 并发合并、Graph 首选 Scope 缓存、`全部邮件` 并发拉取、**Outlook IMAP 双层按需拉取**（最新 3 封 `BODY.PEEK[]` 完整解析并预热正文缓存，开信命中仅约 `0.5ms`；其余 27 封仅拉取邮件头且不误标已读）及前端 80 条详情 LRU 缓存与悬停预加载。
- **高可用批量验活与 Token 生命周期管理**
  - 分别探测并展示 `Graph有效` / `IMAP有效` / `失败` 状态，内置两阶段瞬时网络重试与低并发自动复检、常驻实时进度条与随时停止控制。
  - 自动持久化首选收件通道与微软轮换返回的新 `refresh_token`，支持按天数或 Cron 定时刷新与失败日志追踪。
- **本地优先、隐私可控**
  - 全部账号凭据、分组、标签与可选保留邮件均加密保存在本机 SQLite 中，仓库不包含任何真实密钥、Token 或业务数据。

---

## 功能全景

| 模块 | 能力说明 |
| --- | --- |
| **多协议邮箱支持** | Outlook / Hotmail（Microsoft Graph API + OAuth-IMAP 自动回退）、Gmail / QQ / 163 / 126 / Yahoo / 阿里邮箱及自定义 IMAP；163 邮箱额外支持 POP3 与客户端授权码自动探测 |
| **批量导入与导出** | 支持文本框粘贴与 `.txt` 文件上传（自动识别 UTF-8 / UTF-16 / GB18030），自动识别 OAuth 末两列正/反序格式；支持按分组或勾选项批量导出 |
| **分组、标签与检索** | 多级树形分组、彩色标签、置顶排序、邮箱别名管理、多关键词全局/分组检索（最多 200 词）、按状态与标签组合筛选 |
| **邮件阅读与操作** | 聚焦最新 30 封收件箱/垃圾箱聚合阅读、验证码自动高亮提取、HTML 沙箱净化（本地内置 DOMPurify）、附件下载/打包、原始 MIME 源码查看、批量标为已读与删信 |
| **普通邮箱本地存储** | 设置页可选开启（默认关闭），开启后优先 ~20ms 秒开本地已保留邮件并在后台静默增量同步，断网或重启后仍可回看（详见 [docs/local-mail-retention.md](docs/local-mail-retention.md)） |
| **批量验活与刷新** | 单号验活、选中批量验活、选中/全量刷新 Token、定时刷新（天数 / Cron）、失败重试队列与实时 SSE 进度条 |
| **Outlook OAuth 助手** | 单号重新授权、上传账号暂存与批量自动授权队列 |
| **Cloudflare 临时邮箱** | 多 Cloudflare Worker 渠道管理、自定义/随机/AI 批量生成用户名、自动同步管理员地址列表、全局收件视图与按地址过滤 |
| **只读邮箱分享链接** | 为单个账号生成限时或永不过期的只读共享链接，支持随时取消、批量管理与独立分享阅读页 |
| **邮件转发与代理** | 支持 SMTP、Telegram、企业微信转发（账号级/全局开关、定时检查与日志）；支持全局/分组/账号级 HTTP & SOCKS5 代理及多级回退代理 |
| **多端形态** | 响应式 Web 控制台、Windows 托盘桌面版（`EmailManagement.exe`）、macOS `.app/.dmg` 构建脚本、Docker 镜像、Chrome / Edge 侧边栏扩展 |

---

## 快速开始

### 方式一：Windows 桌面版（开箱即用）

仓库根目录已附带最新构建的 Windows 单文件桌面程序 `EmailManagement.exe`（内置全新液态冰晶多尺寸图标与系统托盘菜单，双击自动启动本地服务并打开浏览器）。

1. 下载本仓库并解压，直接双击根目录的 `EmailManagement.exe`。
2. 如需自定义登录密码或固定加密密钥，建议在 `EmailManagement.exe` 同目录创建 `.env`：

```dotenv
LOGIN_PASSWORD=replace-with-a-strong-admin-password
SECRET_KEY=replace-with-a-long-random-secret
```

> - 独立发布版 EXE 默认将数据目录保存在 `%APPDATA%\Email Management\`；通过本仓库源码构建且同目录存在 `EMAIL_MANAGEMENT_HOME=runtime` 时使用项目内 `runtime/` 目录。
> - `LOGIN_PASSWORD` 仅在数据库首次初始化登录密码时生效；初始化后请在网页右上角「设置」中修改密码，或使用密码重置脚本。
> - 退出程序请右键 Windows 系统托盘图标选择退出。

### 方式二：从源码运行

需要 **Python 3.11+**，在项目根目录执行：

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
.\start-email-management.bat
```

也可以使用 PowerShell 脚本启停：

```powershell
.\start-local.ps1   # 启动本地服务（默认 http://127.0.0.1:5000）
.\stop-local.ps1    # 停止本地服务
```

首次启动会自动在 `runtime/` 下初始化 SQLite 数据库、随机密钥与管理员密码文件：

```text
runtime/data/outlook_accounts.db
runtime/secret_key.txt
runtime/admin_password.txt
runtime/logs/
```

忘记登录密码时可在主机执行：

```powershell
.venv\Scripts\python.exe scripts\reset_login_password.py
```

### 方式三：Docker / Docker Compose

#### 使用预构建 GHCR 镜像

```bash
# 先修改 docker-compose.yml 中的 LOGIN_PASSWORD 和 SECRET_KEY
docker compose up -d
docker compose logs -f
docker compose down
```

#### 本地源码构建镜像

```powershell
Copy-Item .env.example .env.local
docker compose -f docker-compose.build.yml up -d --build
```

> - Docker 部署默认持久化到宿主机的 `./data/`（容器内 `/app/data/outlook_accounts.db`），且默认关闭 `DOCKER_UPDATE_ENABLED`、不挂载 `docker.sock`。
> - 生产部署请**保持单 Worker**（刷新任务、验活任务与 SSE 进度依赖进程内短期状态）。公网 HTTPS 环境建议开启 `SESSION_COOKIE_SECURE=true` 与 `BLOCK_PRIVATE_OUTBOUND_HOSTS=true`。详见 [docs/deployment.md](docs/deployment.md)。

### 浏览器扩展

项目在 `browser-extension/` 提供了 Chrome / Edge Manifest V3 侧边栏扩展（默认快捷键 `Ctrl+Shift+E` / `Command+Shift+E`）：

1. 打开 `chrome://extensions` 或 `edge://extensions`，开启「开发者模式」。
2. 点击「加载已解压的扩展程序」，选择本仓库的 `browser-extension/` 目录。
3. 在扩展中填写本地或自托管服务地址与登录密码即可在侧边栏快速登录并使用。详见 [browser-extension/README.md](browser-extension/README.md)。

---

## 账号导入格式

每行一条账号，网页导入弹窗支持直接粘贴文本或上传 `.txt` 文件：

```text
user@outlook.com----x----client_id----refresh_token
user2@hotmail.com----密码----refresh_token----client_id
user@qq.com----邮箱密码或授权码
custom@example.com----邮箱密码----imap.example.com----993
user@163.com----客户端授权码----pop3
```

- `x` 表示占位无密码（常用于纯 OAuth 的 Outlook / Hotmail 账号）。
- Outlook OAuth 末两列支持 `client_id----refresh_token` 或 `refresh_token----client_id` 两种顺序，导入时自动识别。
- 163 邮箱两段格式 `邮箱----客户端授权码` 会优先尝试 IMAP，认证失败时自动探测 `pop.163.com:995` POP3；也支持显式末尾加 `----pop3` 或 `邮箱----密码----授权码` 格式（POP3 仅支持收件箱，不支持读取垃圾箱或标记已读）。

---

## 收件提速与本地缓存机制

1. **最新 30 条窗口**：所有收件列表接口与前端缓存统一聚焦最新 30 条邮件，取消无意义的历史无限翻页，减少网络载荷与解析开销。
2. **Token 与通道复用**：`access_token` 内存缓存 + Singleflight 并发合并，避免同时请求收件箱/垃圾箱时重复调用微软认证接口；自动记录并优先使用已验证可用的 Graph 或 IMAP 通道。
3. **Outlook IMAP 双层按需拉取**：
   - 每个文件夹最新 3 封使用 `BODY.PEEK[]` 完整拉取（保证胶片条摘要与验证码识别准确、不误标已读），并将正文直接写入短时内存缓存，自动打开第 1 封及点击前 3 封可 ~0.5ms 瞬开；
   - 其余最多 27 封仅拉取 `BODY.PEEK[HEADER.FIELDS (SUBJECT FROM TO DATE)]`，单次列表下载体积压缩约 85%。
4. **前端智能预取**：内置 80 条邮件正文 LRU 缓存，列表返回后后台预取前排正文，鼠标悬停邮件卡片时提前触发预加载。
5. **可选本地持久化**：在「设置」中开启 **普通邮箱本地存储** 后，切回已看过账号可 ~20ms 秒显本地缓存并在后台增量同步最新邮件。

---

## 环境配置

复制 `.env.example` 为 `.env` 后按需修改：

| 变量 | 说明 |
| --- | --- |
| `HOST` / `PORT` | 监听地址与端口（默认 `127.0.0.1:5000`） |
| `LOGIN_PASSWORD` | 首次初始化写入的 Web 登录密码 |
| `SECRET_KEY` | Session 与数据库敏感字段加密密钥，生产环境务必固定并与数据库一同备份 |
| `EMAIL_MANAGEMENT_HOME` | 本地运行数据根目录（源码模式默认 `runtime`） |
| `DATABASE_PATH` | SQLite 数据库文件路径 |
| `EMAIL_MANAGEMENT_ENV_FILE` | 为打包版指定外部 `.env` 配置文件路径 |
| `LOG_LEVEL` | 日志级别（生产推荐 `WARNING`） |
| `HTTP_REQUEST_TIMEOUT` / `IMAP_TIMEOUT` | Graph HTTP 与 IMAP 网络超时（秒，默认 `30` / `45`） |
| `REFRESH_CONCURRENCY` / `VERIFY_CONCURRENCY` | 批量 Token 刷新与批量验活并发数（默认 `8`） |
| `SESSION_COOKIE_SECURE` | HTTPS 部署时设为 `true`（本地 HTTP 请保持 `false`） |
| `BLOCK_PRIVATE_OUTBOUND_HOSTS` | 公网部署设为 `true` 拦截出站访问内网/元数据 IP |
| `TRUSTED_PROXY_IPS` | 反向代理可信 IP / CIDR 列表（未配置时忽略转发头） |
| `MAIL_TLS_CA_FILE` | 可选私有邮件服务器自签 CA 证书路径 |
| `REPOSITORY_OWNER` / `REPOSITORY_NAME` | 版本检查与仓库链接目标（默认指向 `GJ-NA/Email-Management`） |

> 严禁将包含真实密码、Token、API Key 或 Webhook 的 `.env` 提交到 Git。备份时必须同时保留 SQLite 数据库与 `SECRET_KEY`，否则无法解密历史敏感字段。

---

## 数据存储、备份与安全

| 运行方式 | 默认数据目录 |
| --- | --- |
| 源码启动 / 本地源码构建 EXE | `runtime/`（由 `EMAIL_MANAGEMENT_HOME=runtime` 控制） |
| 独立发布版 Windows EXE | `%APPDATA%\Email Management\` |
| Docker / Docker Compose | `./data/`（容器内 `/app/data/`） |

安全细则、CSRF 机制与凭据保护说明请查阅 [docs/security.md](docs/security.md)。

---

## 目录结构

```text
Email Management/
├─ EmailManagement.exe          # 预构建 Windows 单文件托盘桌面版
├─ assets/                      # 矢量 Logo、512px 透明托盘 PNG 与多尺寸 ICO 图标
├─ email_management.py          # Web / 桌面应用主入口
├─ email_management_web/        # 运行时引导、路由分段、收信、验活与 Windows 托盘模块
├─ mail_reader.py               # 邮件读取辅助模块
├─ static/                      # 分模块 CSS（液态玻璃主题）、JS 与本地 DOMPurify
├─ templates/                   # Flask 页面模板（主工作台、登录页、共享邮箱页）
├─ browser-extension/           # Chrome / Edge Manifest V3 侧边栏扩展
├─ scripts/                     # 密码重置、Windows EXE / macOS DMG 打包脚本
├─ tests/                       # 自动化单元测试与契约回归套件（449+ 用例）
├─ docs/                        # 部署、API、安全、本地保留、升级与故障排除文档
├─ runtime/                     # 源码运行本机数据（已忽略）
├─ data/                        # Docker 持久化数据（已忽略）
├─ .env.example                 # 环境变量模板
├─ docker-compose.yml           # GHCR 镜像编排文件
├─ docker-compose.build.yml     # 本地构建编排文件
├─ VERSION                      # 当前版本号（3.0.4）
├─ requirements.txt             # 运行依赖
└─ requirements-dev.txt         # 测试与 PyInstaller 打包依赖
```

---

## 开发、测试与打包

### 安装开发依赖与运行测试

```powershell
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m pytest -q          # 快速 smoke 回归
.venv\Scripts\python.exe -m pytest --full -q   # 完整集成与契约测试（449+ 项）
.venv\Scripts\python.exe -m compileall -q email_management.py email_management_web mail_reader.py scripts tests
```

检查全部前端与扩展 JavaScript 语法：

```powershell
Get-ChildItem static,browser-extension -Recurse -File -Filter *.js |
    ForEach-Object { node --check $_.FullName }
```

> 测试自动使用 `.test_tmp/` 下的隔离数据库，不会读写本机 `runtime/` 业务数据。

### 构建桌面安装包

- **Windows EXE**（基于 `email_management.spec` 与 `assets/email-management-icon.ico`，输出到项目根目录）：

```powershell
.\scripts\build-windows-exe.bat
# 或自动安装缺失的 PyInstaller：
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\build-windows-exe.ps1 -InstallIfMissing
```

- **macOS App / DMG**：

```bash
bash scripts/build-macos-dmg.sh
```

---

## 相关文档与致谢

### 详细文档

- [DEPLOYMENT.md](DEPLOYMENT.md) — 本地快速部署与运行数据路径说明
- [docs/deployment.md](docs/deployment.md) — Windows、Docker、Compose 与生产环境部署
- [docs/local-mail-retention.md](docs/local-mail-retention.md) — 普通邮箱本地存储与增量同步设计
- [docs/api.md](docs/api.md) — HTTP API、外部 API Key 与浏览器扩展接口
- [docs/security.md](docs/security.md) — 密码、Session、CSRF、代理安全与敏感数据加密
- [docs/troubleshooting.md](docs/troubleshooting.md) — 常见错误排查与密码重置
- [docs/upgrade.md](docs/upgrade.md) — 版本升级与数据迁移
- [RELEASE.md](RELEASE.md) — 发版、EXE/DMG/Docker 构建与 GitHub Actions 流程
- [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) — 上游项目与第三方许可证声明

### 来源与致谢

本项目在以下开源项目的基础上进行了本地化整合、重构与持续改进：

1. [assast/outlookEmail](https://github.com/assast/outlookEmail) — Web 主应用、Graph / IMAP 邮件读取、账号与分组管理、Token 刷新基础框架来源。
2. [fangxiaobaiqaq1/outlook-mail-helper](https://github.com/fangxiaobaiqaq1/outlook-mail-helper) — 并发批量验活、收件探测与账号导入格式规范化的参考来源（未直接嵌入其 PHP 应用与数据库）。
3. [CN-Root/OutlookPanel](https://github.com/CN-Root/OutlookPanel) — 上游间接来源项目，依原项目声明保留 MIT 归属说明。

完整许可证与第三方声明详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

### 安全与免责声明

本工具仅限用于管理**本人持有或已获得明确授权**的邮箱账号。请勿用于撞库、盗取账号、未授权访问、批量注册或任何干扰 Microsoft、邮箱服务商及代理网络的行为。使用者须自行遵守所在地法律法规、服务条款与数据保护要求。
