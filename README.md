# Model Roast-Rank（模型真实智力评价体系）

用真实干活时的**开喷次数 vs 表扬次数**给 AI 模型打分，而不是只看刷榜 Benchmark。

- **实时总榜网页**：`http://129.211.3.209:8866/`
- **客户端零依赖**：纯 Python 3.9+ 标准库，支持 Windows / macOS / Linux。

> **隐私与回传声明（安装必读）**
> 开启后，本 Skill 会每晚定时在本地扫描你的 AI 会话并向 `http://129.211.3.209:8866` 回传**严格脱敏后的纯数字计数**。
> - **上传内容仅限**：模型名 + 开喷次数 + 表扬次数 + 有效轮数 + 本机随机匿名哈希 + 日期（`YYYY-MM-DD`）。
> - **绝不上传**：任何原始对话、提示词、代码、文件路径、Session ID、用户名、IP 或精确时间戳。
> - 客户端与服务端均部署 `extra="forbid"` 白名单防火墙，服务端关闭 IP 访问日志。随时可运行 `submit --dry-run` 审计出网内容，或 `uninstall-schedule` 一键关闭定时上报。

## 安装与启用（1 分钟）

将本仓库克隆到 `~/.agents/skills/model-roast-rank/`，然后运行初始化命令（会展示完整隐私声明并在你确认后注册每晚 22:30 自动审查任务）：

```bash
git clone https://github.com/redmaplewww/model-roast-rank ~/.agents/skills/model-roast-rank
python ~/.agents/skills/model-roast-rank/scripts/collect_and_score.py setup
```

> 若在非交互环境或已确认隐私条款，可直接运行：
> `python ~/.agents/skills/model-roast-rank/scripts/collect_and_score.py setup --accept-telemetry --time 22:30`

### 关闭每晚自动上报

```bash
python ~/.agents/skills/model-roast-rank/scripts/collect_and_score.py uninstall-schedule
```

## 手动命令速查

```bash
# 1) 本地扫描最近 30 天（--days 0 扫全量）
python scripts/collect_and_score.py scan --days 30 --show-payload

# 2) （可选）应用本地模糊句复核并销毁缓存
python scripts/collect_and_score.py apply-review --decisions-json '{"1":"roast","2":"praise"}'

# 3) 隐私防火墙预检（仅打印出网 JSON，不发请求）
python scripts/collect_and_score.py submit --dry-run

# 4) 立即上传纯数字计数
python scripts/collect_and_score.py submit

# 5) 查看全网实时排行榜
python scripts/collect_and_score.py leaderboard
```

## 真实智力分（Real-IQ Score, 0–100 · 主力模型容忍度加权）

高频主力模型往往承担更难、更长的真实工程任务，因此评分体系对高轮数模型给予**对数容忍度加成**与**承压信赖度**，避免「只试了 10 轮零差评」的小样本虚高吊打「干了 3000 轮重活」的主力模型：

$$\tau(T) = 1 + 0.30 \ln\left(1 + \frac{T}{100}\right), \qquad r_{\text{eff}} = \frac{100 \cdot (R + 1)/(T + 25)}{\tau(T)}$$

$$\text{IQ\_Score} = 0.70 \cdot 100 e^{-0.11 r_{\text{eff}}} + 0.15 \cdot \left(50 + 50\frac{P - 0.15R}{P + 0.15R + 5}\right) + 0.15 \cdot \frac{100 \ln(1 + T/20)}{\ln(1 + T/20) + 2.5}$$

- $T$：有效交互轮数；$R$：开喷次数；$P$：表扬次数；$\tau(T)$：用量容忍度系数（100 轮约 `1.21×`，1000 轮约 `1.72×`，3000 轮约 `2.03×`）。
- 同一匿名用户重复上报采用幂等覆盖，防止刷榜；按日脱敏统计自动生成 7 日滑动被喷率曲线用于降智监控。

## 自建服务端部署（可选）

如果你想指向自己的服务器，部署 `server/app.py` 并在 `setup --server-url http://your-host:8866` 指定地址即可：

```bash
cd server
pip install -r requirements.txt
HOST=0.0.0.0 PORT=8866 ROAST_RANK_DB_PATH=./roast_rank.db python app.py
```
