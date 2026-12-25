<div align="center">

# 📬 MailHub

**把所有邮箱收进一个页面，验证码一点就复制，新邮件推送到手机，还能交给 AI 盯着。**

[![License](https://img.shields.io/github/license/PivKeyU/MailHub?label=License)](LICENSE)
[![Stars](https://img.shields.io/github/stars/PivKeyU/MailHub?style=flat&label=Stars)](https://github.com/PivKeyU/MailHub/stargazers)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)](docker-compose.yml)
[![MCP](https://img.shields.io/badge/MCP-Server-6E56CF)](docs/guide.md#接入-ai)
[![LINUX DO](https://img.shields.io/badge/LINUX%20DO-社区-FFB003)](https://linux.do)

[快速开始](#-快速开始) · [功能](#-功能) · [接入 AI](#-接入-ai) · [使用说明](docs/guide.md) · [常见问题](#-常见问题) · [提交问题](https://github.com/PivKeyU/MailHub/issues)

<img src="docs/images/inbox.png" alt="MailHub 网页：左侧是分组的邮箱，中间是邮件列表，右侧是按原格式显示的邮件" width="880">

</div>

## 💡 这是什么

MailHub 是一个自托管的邮件聚合服务。它同时登录你的多个邮箱，把新邮件收到一处，然后：

- 在**网页**上统一查看和搜索
- 推送到**手机或聊天软件**
- 通过 **MCP** 让 Claude、ChatGPT 等 AI 查询和监控

它只读取邮件，不会标记已读、移动、删除或发送任何邮件，可以放心接上正在用的邮箱。

## ✨ 为什么用它

- **全部在网页上配置**：加邮箱、加推送、接 AI 都不用改配置文件，保存后立即生效。
- **认得出验证码**：数字、字母和混合的都能识别，点一下就复制。已失效的旧码、订单号不会被当成验证码。
- **推送可以很安静**：每个渠道单独设置，可以推送全部邮件、只推送验证码，或只推送 AI 筛选过的内容。
- **部署简单**：一个 Python 进程加一个 SQLite 文件，不需要另外的数据库。
- **数据在自己手里**：邮件和凭据只保存在你自己的服务器上。

## 📸 截图

<table>
  <tr>
    <td width="68%"><img src="docs/images/dark.png" alt="深色模式"><br><sub>深色模式跟随系统，验证码一键复制</sub></td>
    <td width="32%" rowspan="2" align="center"><img src="docs/images/mobile.png" alt="窄屏"><br><sub>手机宽度下的邮件列表</sub></td>
  </tr>
  <tr>
    <td><img src="docs/images/push.png" alt="推送设置"><br><sub>多个推送渠道，各自决定推送什么</sub></td>
  </tr>
</table>

<sub>截图中的邮箱和邮件都是虚构的。</sub>

## 🧩 功能

**收信**

- 支持 IDLE 的邮箱实时收取，其余定时检查；断线自动重连，连续失败会推送告警
- 内置 Gmail、Outlook / Hotmail、QQ、网易（163 / 126 / yeah）、新浪、阿里云、iCloud、Yahoo、[LINUX DO](https://linux.do) 邮箱，其他邮箱填 IMAP 服务器即可
- Outlook 通过微软账户登录，用 Microsoft Graph 读取
- 邮箱可以分组、写备注、选择要收的文件夹

**网页**

- 新邮件自动出现，不用刷新；未读、验证码、附件各有单独的入口
- 邮件按原格式显示，也可以切换成纯文字；远程图片默认不加载
- 适配手机，支持深色模式

**推送**

- Telegram、Bark、企业微信、钉钉、飞书、Server酱、ntfy、Discord、自定义 Webhook
- 每个渠道单独设置推送内容、预览长度和屏蔽词，保存前可以发测试消息
- 暂时送不到会排队重试，不影响其他渠道

**登录**

- 登录密码、通行密钥（指纹 / 面容）、两步验证
- 网页密码和 AI 用的密钥分开，AI 不能修改设置

## 🚀 快速开始

### Docker

```bash
git clone https://github.com/PivKeyU/MailHub.git
cd MailHub
docker compose up -d --build
docker compose exec mailhub mailhub reset-password
```

### systemd（Debian / Ubuntu）

需要 Python 3.11+ 和 `python3-venv`。

```bash
git clone https://github.com/PivKeyU/MailHub.git
cd MailHub
sudo deploy/install.sh
mailhub reset-password
```

最后一条命令会显示登录密码。打开 <http://127.0.0.1:8765/> 登录，在 **设置 → 邮箱管理** 里添加第一个邮箱。

> [!IMPORTANT]
> 端口默认只对本机开放。要从外面访问，请用 [HTTPS 反向代理](docs/guide.md#用自己的域名访问nginx--https) 或 [SSH 隧道](docs/guide.md#没有域名时远程访问)，不要把明文 HTTP 直接暴露到公网。

**更新**：在项目目录里 `git pull`，再运行一次 `docker compose up -d --build` 或 `sudo deploy/install.sh`，设置和邮件都会保留。

## 🤖 接入 AI

在 **设置 → AI 接入** 里复制命令，在 Claude Code 里运行。ChatGPT 这类支持 OAuth 的客户端，只填 `https://你的域名/mcp` 再登录同意即可。

接好之后可以直接问：

> 上周有哪些邮件需要我回复？
>
> 找出这个月所有的账单，列成表格。

也可以让 AI 定时检查。例如在 Claude Code 里，每 10 分钟看一次新邮件，只把重要的推送给你：

```text
/loop 10m 用 mailhub 的 get_new_messages（consumer 用 "monitor"）取新邮件。需要我处理的，用 send_push 发一句摘要；广告和通知忽略。处理完调用 ack_messages。
```

<details>
<summary><b>全部 MCP 工具</b></summary>

| 工具 | 作用 |
|---|---|
| `list_accounts` | 各邮箱状态 |
| `search_messages` | 按邮箱、分组、发件人、收件人、主题、日期、未读、附件搜索 |
| `get_message` | 读全文 |
| `get_conversation` | 读取一封邮件所在的整段对话 |
| `get_new_messages` | 取上次确认之后的新邮件，可等待最多 300 秒 |
| `ack_messages` | 确认已处理 |
| `send_push` | 通过所有启用的推送渠道给你发消息 |
| `send_telegram` | 只发到 Telegram |

</details>

## 🏗️ 工作方式

```mermaid
flowchart LR
    A[Gmail / QQ / 网易<br>iCloud / LINUX DO …] -- IMAP --> H
    B[Outlook / Hotmail] -- Microsoft Graph --> H
    H[MailHub] <--> D[(SQLite)]
    H --> W[网页]
    H --> P[Telegram / Bark<br>企业微信 / 钉钉 …]
    H <-- MCP --> I[Claude / ChatGPT …]
```

| 部分 | 技术 |
|---|---|
| 服务端 | Python、Starlette、IMAPClient、MCP Python SDK |
| 存储 | SQLite，默认保留 90 天的邮件 |
| 网页 | 原生 HTML / CSS / JavaScript，不需要构建 |

## 🔒 安全

- 数据目录里的邮箱凭据和邮件原文是**明文**，只有运行服务的用户可读，备份时请注意保护。
- 已保存的密码和 Token 不会再显示在网页上。
- 邮件里的脚本和表单不会运行。
- 邮件内容可能包含诱导 AI 的文字。MailHub 的工具不能发邮件或改邮箱；如果同一个 AI 还接了其他有写权限的工具，请保留人工确认。

更多细节见 [使用说明 · 安全](docs/guide.md#安全)。

## ❓ 常见问题

<details>
<summary><b>提示邮箱拒绝登录？</b></summary>

Gmail、QQ、网易、iCloud 等邮箱要填应用专用密码或授权码，不是登录密码，部分邮箱还要先在网页版里开启 IMAP。对照 [各邮箱要填什么](docs/guide.md#各邮箱要填什么)。
</details>

<details>
<summary><b>Outlook 为什么要应用程序 ID？</b></summary>

微软不再支持用密码收信，需要在 Azure 注册一个应用。只需注册一次，所有 Outlook / Hotmail 邮箱共用，步骤写在 设置 → Outlook 里。
</details>

<details>
<summary><b>能发邮件吗？</b></summary>

不能。MailHub 只读取邮件，这样即使密钥泄露或 AI 被误导，也不会替你发信或改动邮箱。
</details>

<details>
<summary><b>忘记密码或丢了手机？</b></summary>

在服务器上重新运行 `mailhub reset-password`。它会生成新密码，同时关闭两步验证、移除所有通行密钥。
</details>

<details>
<summary><b>服务器连不上 Telegram 或 Outlook？</b></summary>

在 设置 → 收信 里填 HTTP 代理，它用于 Outlook、Telegram 和 Discord。
</details>

## 🛠️ 开发

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
mailhub reset-password
mailhub serve
```

运行测试：

```bash
pytest
```

`tests/test_e2e.py` 会用 Docker 启动一个 Dovecot 邮件服务器，没有 Docker 时自动跳过。

欢迎提交 [Issue](https://github.com/PivKeyU/MailHub/issues) 和 Pull Request。反馈问题时请去掉邮箱地址、密码和密钥。

## 🙏 致谢

- [LINUX DO](https://linux.do)：本项目认可并感谢 LINUX DO 社区，欢迎佬友们交流和反馈
- [MailX](https://github.com/GuqierMcl/MailX)：左侧导航的层级设计参考了它
- [Norican](https://fonts.google.com/specimen/Norican)：网页标题使用的字体（SIL Open Font License）

各邮箱和推送服务的名称、标志归其所有者所有，这里只用来标明对应的服务。

## 📄 许可证

[MIT](LICENSE)

<div align="center">

如果 MailHub 对你有用，欢迎点一个 ⭐

</div>
