# API Perks

*Daily check-ins for free API credits.*

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB)](https://www.python.org/)
[![Manual check-in test](https://github.com/char1eslu/api-perks/actions/workflows/checkin.yml/badge.svg)](https://github.com/char1eslu/api-perks/actions/workflows/checkin.yml)
[![BSD 2-Clause](https://img.shields.io/badge/license-BSD--2--Clause-blue)](LICENSE)

在服务器上统一管理 AnyRouter、AgentRouter、星驰、OmniAI 和 LuminaAI 的每日签到。支持多账号、北京时间每日去重、失败重试和 Telegram 通知。日常任务由 systemd 调度，GitHub Actions 提供手动测试入口。

## 支持站点

| 站点 | 配置凭据 | 签到确认 |
| --- | --- | --- |
| AnyRouter | 用户 ID 和网页刷新 Cookie，或有对应权限的个人访问令牌 | 站点确认的签到日期与北京时间当天一致 |
| AgentRouter | 邮箱和密码 | 登录时由站点确认签到 |
| 星驰 API（Sub2API） | 用户 ID 和网页刷新令牌 | 站点确认今日已领取 |
| [OmniAI](https://sub.omniai.cc/checkin/)（Sub2API） | 邮箱和密码 | 签到日历确认北京时间当天已领取 |
| [LuminaAI](https://api.luminaai.dpdns.org/profile)（New API） | 用户 ID 和网页刷新 Cookie | 签到记录确认北京时间当天已领取 |

## 快速开始

在 Linux 服务器上准备 Git、Python 3.11+、`uv`、`xvfb`、`xauth` 和 Chromium 所需的系统库。用运行签到任务的账号克隆仓库并安装依赖。

```bash
git clone https://github.com/char1eslu/api-perks.git
cd api-perks
uv sync --no-dev --locked
PLAYWRIGHT_BROWSERS_PATH="$PWD/.runtime/playwright" uv run --no-sync playwright install chromium
test -e .env || install -m 0600 .env.example .env
```

按 [`.env.example`](.env.example) 填写 `.env`。在 `ANYROUTER_ACCOUNTS` 中可同时配置 AnyRouter、AgentRouter、OmniAI 和 LuminaAI，后两者的 `provider` 分别填 `omniai` 和 `lumina`。LuminaAI 使用个人资料页的用户 ID 和 `new_api_refresh` Cookie。`XINGCHI_ACCOUNTS` 单独配置星驰。需要 Telegram 通知时，再填 `TELEGRAM_BOT_TOKEN` 和 `TELEGRAM_CHAT_ID`。

## 定时运行

仓库提供 [systemd 服务](deploy/api-perks.service) 和 [定时器](deploy/api-perks.timer)。服务文件以 Oracle 上的 `/home/ubuntu/api-perks`、`ubuntu` 用户为例。部署到其他路径或用户时，先调整服务文件。自行部署时，把 `API_PERKS_GITHUB_REPO` 改为自己的公开仓库 `所有者/仓库名`。只用定时签到时，删除这一行即可。

```bash
sudo install -m 0644 deploy/api-perks.service deploy/api-perks.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now api-perks.timer
```

签到轮次在北京时间每小时的 `:08` 和 `:38` 开始。当天已确认的账号会跳过，失败账号在下一轮重试。升级或迁移时保留 `.env`、`.anyrouter_sessions/` 中的加密会话，以及 `.runtime/daily.json` 中的签到记录。每份刷新凭据只交给一个运行环境使用，以便它持续保存最新令牌。

## 手动测试

仓库所有者可以在 [Manual check-in test](https://github.com/char1eslu/api-perks/actions/workflows/checkin.yml) 选择 `main`，点击 **Run workflow**。代码测试通过后，Oracle 通常在两分钟内收到请求，并复查所有已配置的账号。实际签到结果会写入服务日志，也可通过 Telegram 查看。

```bash
sudo journalctl -u api-perks.service -n 50 --no-pager
```

## 致谢

- 多账号签到框架和 AnyRouter 适配基于 [millylee/anyrouter-check-in](https://github.com/millylee/anyrouter-check-in)。
- AgentRouter 邮箱登录签到与额度换算流程参考 [88lin/agentrouter-auto-signin](https://github.com/88lin/agentrouter-auto-signin)。
- 三站适配与星驰签到状态字段的公开对照资料见 [qixing-jk/all-api-hub](https://github.com/qixing-jk/all-api-hub)。
- 星驰签到确认与奖励回读的公开示例见 [L0NE-6/Xingchi-Daily](https://github.com/L0NE-6/Xingchi-Daily)。

## 许可证

本项目沿用 [BSD 2-Clause](LICENSE)。AgentRouter 参考项目的 MIT 许可见 [第三方声明](THIRD_PARTY_NOTICES.md)。
