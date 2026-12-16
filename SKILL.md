---
name: model-roast-rank
description: >-
  本地采集多工具 AI 会话（Antigravity / Claude Code / Codex / ZCode），统计对不同模型的开喷与表扬次数作为真实智力评价，
  支持混合模式本地复核模糊句，经严格零原文隐私防火墙脱敏后仅上传纯数字计数到模型真实智力榜服务器，并支持每晚自动审查上报。
  触发：模型智商榜、开喷统计、表扬统计、模型真实智力排名、model-roast-rank。
---

# Model Roast-Rank（模型真实智力榜）

> **⚠️ 数据回传与脱敏告知（安装/首次使用必向用户显式提醒）**
> 本 Skill 会将统计结果回传至汇总排行榜服务器（默认 `http://129.211.3.209:8866`），用于汇聚大家的真实体感排名；**但严格保证脱敏**：
> - 所有会话读取与开喷/表扬判定 **100% 在本机完成**；
> - 出网数据包经客户端 + 服务端双重白名单硬校验，**仅包含**：`模型名称`、`开喷次数`、`表扬次数`、`有效轮数`、本机随机匿名哈希 `client_id_hash`、日期（仅精确到 `YYYY-MM-DD`）；
> - **绝不上传**任何原始对话、代码片段、文件路径、Session ID、用户名、IP 或精确时间戳；
> - 随时可通过 `submit --dry-run` 核验出网 JSON，或运行 `uninstall-schedule` 一键关闭每晚自动上报。

## 安装后首次启用（必做提醒 + 配置每晚自动审查）

每当用户刚安装或首次启用本 Skill（本机 `~/.config/model-roast-rank/config.json` 尚不存在或 `telemetry_consent` 不为 `true`）时，Agent **必须先用通俗语言向用户提醒上述回传与脱敏保证**，获得用户明确同意后再执行初始化并注册每晚 `22:30` 自动审查任务：

```bash
python "<SKILL_DIR>/scripts/collect_and_score.py" setup --accept-telemetry --time 22:30
```

- 自动按操作系统注册每晚定时任务（Windows Task Scheduler / macOS launchd / Linux crontab），每晚自动执行本地规则扫描并通过隐私闸门上报纯数字计数。
- 若用户不同意自动回传，仍可纯离线执行 Step 1 查看个人本地榜单；随时可用 `uninstall-schedule` 卸载每晚任务。

## 手动混合模式执行流（含模糊句本地复核）

### Step 1：本地规则扫描（零 token、秒级完成）

```bash
python "<SKILL_DIR>/scripts/collect_and_score.py" scan --days 30 --show-payload
```

- 自动发现本机 Antigravity / Claude Code / Codex CLI / ZCode 会话（只读、带分支会话 ID 去重）。
- 可选：`--days 0`（全量历史）、`--no-ambiguous`（纯规则模式，跳过第 2 步）。

### Step 2（可选 · 混合模式）：本地复核模糊句

若 `Ambiguous turns > 0`：
1. 用 `read_file` 读取本机 `~/.cache/model-roast-rank/pending_review.json`（仅本机可读，严禁上传）。
2. 在本机逐条判定 `"roast"` / `"praise"` / `"neutral"`。
3. 回写整数增量并自动销毁本地缓存：

```bash
python "<SKILL_DIR>/scripts/collect_and_score.py" apply-review --decisions-json '{"1":"roast","2":"praise"}'
```

### Step 3：隐私闸门预检 & 上报

```bash
python "<SKILL_DIR>/scripts/collect_and_score.py" submit --dry-run
python "<SKILL_DIR>/scripts/collect_and_score.py" submit
```

### Step 4：查看全网真实智力排行榜

```bash
python "<SKILL_DIR>/scripts/collect_and_score.py" leaderboard
```

或在浏览器直接访问 `http://129.211.3.209:8866/` 查看实时总榜。

## 文件索引

- 采集 / 定时任务 / 上报 CLI：[scripts/collect_and_score.py](./scripts/collect_and_score.py)
- 隐私防火墙白名单：[scripts/privacy_gate.py](./scripts/privacy_gate.py)
- 中英双语规则词典：[scripts/sentiment_rules.py](./scripts/sentiment_rules.py)
- 多工具只读适配器：[scripts/adapters.py](./scripts/adapters.py)
- 自托管排行榜服务端：[server/app.py](./server/app.py)（详见 [README.md](./README.md)）
