# 部署说明

本项目只包含程序、配置模板和正式事实种子，不包含任何 API 密钥、飞书 Webhook 或本机隐私路径。
密钥只通过用户级环境变量或 `.env`（不入库）注入，禁止写入任何配置文件。

> 选情研判（台南/新北半月研判报告的生成、人工终审与交付）已从本项目移除，
> 不再提供任何研判命令或计划任务。已安装的旧研判任务需按下文「清理旧研判计划任务」手工卸载。

## 环境变量

完整列表见 `.env.example` 与 `README.md`「配置」一节。常用项：

| 变量 | 用途 |
| --- | --- |
| `NOTIFIER` | `console` / `feishu` / `telegram` |
| `FEISHU_APP_ID` / `FEISHU_APP_SECRET` / `FEISHU_CHAT_ID` | 飞书自建应用（新闻推送、Word 简报上传） |
| `FEISHU_WEBHOOK_URL` | 飞书 Webhook（旧渠道，仅文本） |
| `SUMMARIZER_*` | 文章梗概 LLM 端点（默认本地 Command Code 网关） |
| `DISABLE_FEISHU_SEND` | 设为 `1` 时停用飞书发送（验证/演练时使用） |

## 一次性部署步骤

1. 解压或检出项目（保持目录结构完整）。
2. 安装 Python 依赖：`pip install -r requirements.txt`。
3. 复制 `.env.example` 为 `.env` 并填写所需变量。
4. 安装计划任务（均可重复执行；候选监控安装脚本支持 `-DryRun` 只打印不注册）：

| 计划任务 | 安装 | 状态 | 卸载 |
| --- | --- | --- | --- |
| `Taiwan News Monitor`（新闻采集/摘要/Word 简报/推送） | `install_task.bat` | `task_status.bat` | `uninstall_task.bat` |
| `Tainan Election Candidate Monitor`（每 30 分钟） | `powershell -File scripts\install_candidate_monitor_task.ps1` | `scripts\status_candidate_monitor_task.ps1` | `scripts\uninstall_candidate_monitor_task.ps1` |
| `New Taipei Election Candidate Monitor` | 同上加 `-Election new_taipei` | 同上加 `-TaskName "New Taipei Election Candidate Monitor"` | 同上加同样的 `-TaskName` |

5. 验证 KOL 账号（联网执行；未验证账号不会被采集）：

   ```
   python -m app.social_monitor.cli list --category kol
   python -m app.social_monitor.cli verify --account-id <account_id> --url <YouTube 频道 URL 或 RSS feed URL>
   ```

   YouTube 账号由公开频道 feed 采集，无需 API Key；Facebook/Threads/X 账号需提供 RSS 桥接 feed URL 才能采集。
   验证结果保存在 `data/social_monitor/account_verifications.json`（运行数据，勿删）。
6. 手工立即运行新闻任务一次：`run_task_now.bat`，核对 Word 简报（含「民调动态」「地下赌盘动态」「KOL 社群动态」小节）与飞书结果。
   民调与地下赌盘来源需能访问 `news.google.com`。

## Linux 服务器一键更新（`scripts/server_update.sh`）

在应用目录执行（会先备份 `data/*.db` 与 `.env`，在临时目录用新版本跑完测试，通过后才切换代码，期间暂停计时器）：

```
sudo PYTHON=<服务所用的 python> scripts/server_update.sh <分支> [预期提交前缀]
```

首次使用（当前部署版本还没有此脚本）：

```
git fetch origin <分支> && git show FETCH_HEAD:scripts/server_update.sh > /tmp/server_update.sh
sudo PYTHON=<服务所用的 python> bash /tmp/server_update.sh <分支> [预期提交前缀]
```

测试失败、提交不符或服务器上有人改过受控文件时，脚本会停下且不切换代码；结尾打印回退命令。

## 突发事件快速提醒（`app/fast_alerts/`，默认关闭）

独立常驻服务，每分钟查看较快的媒体与机关发布页；判定为突发且重点后立即提醒，专报照旧随后写。
它只读 `news.db`，自己的记录在 `data/fast_alerts.db`，与专报服务共用，同一事件只提醒一次。

另外，专报服务（`deploy/tw-news-event-feishu/event_feishu.py`）已改为**判定通过即发群提醒**，不再等专报写完，
也不受每日专报上限影响。更新该脚本后立即生效，无需开启下面的开关。若服务器运行的是另存的副本，请一并替换。

1. 核对来源（不储存、不发送）：`python -m app.fast_alerts.cli check`
2. 在 `.env` 设定（机器人与群沿用专报服务的 `EVENT_FEISHU_*`，未设则用 `FEISHU_*`）：

   ```
   FAST_ALERTS_ENABLED=true
   FAST_ALERTS_MODE=trial
   FAST_ALERTS_ANALYST_CHAT_ID=<分析员会话的 chat_id>
   ```

3. 测试通道：`python -m app.fast_alerts.cli test-send`（只发到分析员会话）
4. 修改 `deploy/tw-news-fast-alerts/tw-news-fast-alerts.service` 中的路径与用户，复制到 `/etc/systemd/system/`，然后：

   ```
   sudo systemctl daemon-reload && sudo systemctl enable --now tw-news-fast-alerts
   ```

5. 试运行 1–2 天，用 `python -m app.fast_alerts.cli stats --days 2` 查看时效与误报。
   满意后把 `FAST_ALERTS_MODE` 改为 `live` 并 `sudo systemctl restart tw-news-fast-alerts`。

发错时更正：在分析员会话输入 `更正 <编号> <内容>`（需开启成员回报），或执行
`python -m app.fast_alerts.cli correct --id <编号> --text "<内容>"`。

可选功能：

| 功能 | 开启方式 | 事前准备 |
| --- | --- | --- |
| 离岛断网 | `FAST_ALERTS_PROBES=true` | 确认 `config/fast_alerts.yaml` 的网站主机确实设在当地，否则海缆中断时仍连得上，不会报警 |
| 成员回报 | `FAST_ALERTS_INBOX=true` | 飞书开发者后台：事件与回调改用长连接，订阅 `im.message.receive_v1` 与 `card.action.trigger`，开通 `im:message.group_at_msg:readonly`；机器人须在两个会话中 |
| 船只滞留 | `AISSTREAM_API_KEY=...` | 在 aisstream.io 免费申请；先执行 `python -m app.fast_alerts.cli ais-check` 确认台海有覆盖；请分析员修正海缆区范围 |

## 一键验证与开启功能（控制台只能输入短命令时）

```
sudo scripts/verify_all.sh            # 全部检查（会用少量 AI 预算）；--no-ai 跳过模型步骤
cat /opt/backups/verify-<时间>/report_00.txt   # 报告按约 3000 字节分段：report_00、report_01……
sudo scripts/enable_features.sh pla tagging extraction weekly   # 只开启已审核通过的功能
```

`verify_all.sh` 只做检查：重新解析已存 PLA 报告、标注计划、试抽少量事实、写草稿文件；不批准、不发送、不改 `.env`。`enable_features.sh` 先备份 `.env`，只追加尚未设置的开关。

## 台海安全试点（Program 4）上线步骤

以下均为可选，且只读写本机文件与 `news.db` 新表，不发送飞书：

1. 首次运行后，`news.db` 会自动新增 `article_texts` 表（schema v8）；检索、共军日报、事实抽取的表在首次使用时创建。
2. 验证国防部共军动态日报解析（需能访问 `www.mnd.gov.tw`）：

   ```
   python -m app.military.pla_activity --check
   ```

   与国防部网页核对数字；不一致时把输出交给开发者。核对无误后回填历史（约 15 分钟）并开启每日采集：

   ```
   python -m app.military.pla_activity --backfill-days 730
   ```

   在 `.env` 设 `PLA_ACTIVITY_ENABLED=true`。
3. AI 花费：`python -m app.ai_usage` 查看本月预估花费（上限 `AI_MONTHLY_BUDGET_USD`，默认 15 美元）。
4. 事实抽取（使用 AI 预算）：先手动 `python -m app.pilot.claims extract --days 7 --limit 10` 并用 `list` 抽查；满意后可设 `PILOT_EXTRACTION_ENABLED=true`。
5. 周报草稿：`python -m app.pilot.weekly generate --week-ending <周日日期>`，编辑 `data/assessments/p4/<日期>/draft.md` 后 `approve`。

回退：切回 `claude/optimize-hot-paths` 即可，新增表会被旧代码忽略。

## 清理已移除功能的旧计划任务

旧版本可能已在部署电脑注册以下选情研判与候选事实自动发布任务；新代码不再包含其入口
（研判功能与正式事实库/发布功能均已移除），任务继续运行只会报错。
请以管理员 PowerShell 逐一卸载（不存在时会提示，可忽略）：

```powershell
foreach ($name in @(
    "Tainan Election Assessment",
    "New Taipei Election Assessment",
    "Taiwan Election Assessment - Day 9",
    "Taiwan Election Assessment - Day 22",
    "Tainan Election Fact Auto Publisher",
    "New Taipei Election Fact Auto Publisher"
)) {
    if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $name -Confirm:$false
        Write-Host "已卸载：$name"
    } else {
        Write-Host "任务不存在：$name"
    }
}
```

部署目录中如残留旧 `app\assessment\`、`app\election_context\`、`config\election_assessment*.yaml`、
`config\coverage_acceptance_rules.yaml`、`scripts\*assessment*`、`scripts\*auto_publish*`、
`run_auto_publish_candidates*.bat` 等文件，可在确认任务已卸载后手工删除。
`data\election_assessment\`、`data\reports\` 下的历史报告与正式事实数据**不要删除**，
它们作为历史归档保留。

## 安全事件处理

历史记录显示 `.env.example` 曾包含真实 `FEISHU_APP_ID`/`FEISHU_APP_SECRET`，视为凭据泄露事件：

1. 在飞书开发者后台重置 App Secret；
2. 如 Webhook 曾进入任何文件，重新生成 Webhook；
3. 更新部署电脑用户级环境变量或 `.env`（不写入项目文件）。

Git 历史处理：如审计发现 Git 历史存在旧凭据，仅提供人工处置建议（git filter-repo/rebase/force push
必须由管理员在确认传播范围后手动执行），Secret 轮换是强制项。
