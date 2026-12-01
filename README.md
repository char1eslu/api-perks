# API Perks

*Daily check-ins for free API credits.*

API Perks 在 Oracle 上为 AnyRouter、AgentRouter 和星驰的已有账号执行每日签到。每个账号按北京时间去重，失败账号每半小时重试。结果写入 systemd 日志，配置 Telegram 后也会推送。

| 站点 | 账号配置 | 签到确认 |
| --- | --- | --- |
| AnyRouter | 用户 ID 与网页刷新 Cookie，也可用个人访问令牌 | 站点确认签到或返回今日已签 |
| AgentRouter | 邮箱和密码 | 登录响应 `checked_in` |
| 星驰 | 用户 ID 与网页刷新令牌 | 站点确认今日已领 |

### Oracle

当前服务通过 `api-perks.timer` 启动，定时签到在每小时的 `:08`、`:38` 检查。当天签过的账号会跳过。仓库附带 [systemd 单元](deploy/)。新机器部署时按实际路径调整单元，安装 `xvfb` 和 Chromium 所需系统库，然后准备运行环境。

```bash
uv sync --no-dev --locked
PLAYWRIGHT_BROWSERS_PATH="$PWD/.runtime/playwright" uv run --frozen playwright install chromium
```

账号字段见 [配置示例](.env.example)。把生产配置存到部署目录的 `.env`（权限 `0600`）。保留 `.anyrouter_sessions/` 下的加密会话和 `.runtime/daily.json`。旋转后的令牌只有当前这一份有效，同一初始会话只交给一个运行环境使用。

### 手动测试

在 [Actions → Manual check-in test](https://github.com/char1eslu/api-perks/actions/workflows/checkin.yml) 的 `main` 分支点击 **Run workflow**。代码测试通过后，Oracle 通常在两分钟内接到请求并复查所有账号。GitHub 显示代码测试是否通过，真实签到结果看 Telegram 或服务日志。

```bash
ssh oracle 'sudo journalctl -u api-perks.service -n 100 --no-pager'
```

手动入口仅接受仓库所有者从主分支发出的请求。GitHub 无需站点令牌或 Oracle 登录凭据。站点要求人工验证时，请在站点正常完成验证。

本项目基于 [millylee/anyrouter-check-in](https://github.com/millylee/anyrouter-check-in)，保留原 [BSD 2-Clause 许可](LICENSE)。AgentRouter 登录签到流程参考 [88lin/agentrouter-auto-signin](https://github.com/88lin/agentrouter-auto-signin)。
