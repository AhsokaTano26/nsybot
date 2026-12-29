# 部署说明

[返回项目首页](../README.md) · [QQ 官方 Bot 接入](qq-official-bot.md)

推荐使用 Docker Compose。部署前在 QQ 开放平台创建机器人，获取 AppID 与 AppSecret；接入方式和 OpenID 的获取见 [QQ 官方 Bot 接入](qq-official-bot.md)。

## Docker

```bash
git clone https://github.com/AhsokaTano26/nsybot.git
cd nsybot
mkdir -p data
cp .env.example .env.prod
```

编辑 `.env.prod`，将示例占位值替换为实际配置，完成后启动：

```bash
docker compose up -d
docker compose logs -f nonebot
```

容器启动时自动执行 `nb orm upgrade`，创建或升级数据表，无需手动创建空数据库文件。`./data` 挂载到容器的 `/app/data`，用于保存 SQLite 数据；更新前备份该目录。

生产 Compose 固定每 20 分钟采集，使用单个 Gunicorn worker，整个容器内存上限为 **300,000,000 字节（300 MB）**，且禁止额外 swap。Gunicorn 配置也固定为一个 worker，避免多进程重复执行定时任务。资源边界、状态机和容器验证方法见 [性能与资源预算](performance.md)。

[RSS 正文卡片](rss.md#正文与图片投递)的迁移 `c7d6a584bf12` 新增 `Group_config.include_original` 和 `rss_feed_cache.avatar_url`。后续迁移 `f61c5ea109be` 创建头像缓存表 `rss_avatar_cache`，与现有 SQLite 数据一起持久化。已关闭翻译的群保留仅原文，其他群默认仅译文。迁移 `ab37209e84cf` 新增 `Group_config.show_original_link`，新群和已有群默认关闭「查看原文」。可在群内发送 `群组配置 查看原文 开` 恢复链接。Docker 镜像已包含中日文字体、彩色表情字体和组合字符排版库，升级时需要使用新镜像。

`rss_twitter_hub` 和 `rss_twitter_hub_notice` 分别保存各实例的停用、失败与冷却状态和 QQ 运维群待发报告。已有的账号窗口、文章、图片游标、群推送记录、入库补偿队列和 Kuma 上报记录均保留。单实例故障和整体采集状态分开报告，详见 [RSS 说明](rss.md#twitter-限流与上下线通知)。

发布镜像为 [tano26/nsybot:latest](https://hub.docker.com/r/tano26/nsybot/tags)，也可从当前代码构建：

```bash
docker compose up -d --build
```

使用发布镜像更新：

```bash
docker compose pull
docker compose up -d
```

默认使用 WebSocket 接收事件，Compose 只声明容器内 HTTP 端口，不向宿主机发布端口。同一 VPS 上的 aiaibot 可通过共享 Docker 网络调用 [内部图片同步 API](image-sync.md)。若使用 Webhook，需要自行配置公网回调和端口映射，并在反向代理拒绝 `/internal/` 路径，见 [QQ 接入说明](qq-official-bot.md#配置)。

## 环境配置

完整示例见 [`.env.example`](../.env.example)。常用配置如下：

| 配置 | 用途 |
| --- | --- |
| `QQ_APP_ID` / `QQ_APP_SECRET` | QQ 官方机器人的 AppID 与 AppSecret |
| `QQ_USE_WEBSOCKET` | 默认 `true`，使用官方 WebSocket 事件连接 |
| `SUPERUSERS` | 超管成员 OpenID 的 JSON 数组，如 `'["member_openid"]'` |
| `SQLALCHEMY_DATABASE_URL` | Docker 使用 `sqlite+aiosqlite:////app/data/db.sqlite3` |
| `RSSHUB_HOST` | 首个 RSSHub 实例地址，插件默认 `https://rsshub.app`，需替换示例占位值 |
| `RSSHUB_HOST_BACK` | 其他实例地址的 JSON 数组，单实例可设为 `[]`。X 在可调度实例间轮询，其他平台按主备顺序使用 |
| `REFRESH_TIME` | 全账户 RSS 采集间隔，单位分钟，默认 `20`；全天运行 |
| `RSS_PUSH_INTERVAL` | 独立 QQ 缓存推送检查间隔，单位秒，默认 `60`；夜间休息规则保留 |
| `RSS_FETCH_RETRY_BASE` | 网络或服务异常的首次重试等待秒数，默认 `2`，最多重试三次 |
| `RSS_TWITTER_HUB_FAILURE_THRESHOLD` | 单台实例连续耗尽重试的次数，默认 `3`，范围 1–20。X 鉴权被拒、限流或明确要求等待超过 30 秒时立即隔离 |
| `RSS_TWITTER_FAILURE_THRESHOLD` | 连续多少个 X 目标出现全源网络或服务故障后暂停本轮，默认 `3`，范围 1–20 |
| `RSS_TWITTER_COOLDOWN` | 实例隔离及整体退避的默认秒数，默认 `900`，范围 1–86400。各实例单独遵守更长的 `Retry-After`，最长一天 |
| `RSS_INGEST_RETRY_INTERVAL` | 独立入库补偿检查间隔，默认 `60` 秒 |
| `RSS_INGEST_RETRY_BATCH` | 每次补偿最多处理的到期条目数，默认 `100` |
| `RSS_FEED_MAX_BYTES` | 解压后单次 RSS 响应上限，默认 `4194304`（4 MiB），最多 8 MiB |
| `RSS_ENTRY_MAX_BYTES` | 单条原始 JSON 上限，默认 `262144`（256 KiB），最多 1 MiB |
| `RSS_INGEST_RETRY_MAX_BYTES` | 每批补偿加载的原始数据上限，默认 4 MiB，最多 8 MiB |
| `RSS_INGEST_RETRY_MAX_SECONDS` | 每批补偿处理时间预算，默认 1 秒，最多 5 秒；在条目之间检查 |
| `TRANS_PLATFORM` | 自动推送和手动查询共用翻译服务。0 为默认 DeepSeek，1 为 Ollama，2 为阿里，3 为百度 |
| `API_KEY` / `MODEL_NAME` | 翻译服务密钥与模型名。阿里和百度还需要 `SECRET_KEY` |
| `TARGET_GROUP_OPENID` | 可选的 QQ 运维群 OpenID，接收单台实例的故障、接管和恢复报告，以及机器人原有的运维消息 |
| `UT_URL` | 可选的 Uptime Kuma Push URL，监控 X 整体可用性。心跳间隔需覆盖采集间隔、一轮耗时和上报延迟 |
| `BIRTHDAY_REMINDER_ENABLED` | 生日定时提醒开关，默认 `true` |
| `EXCHANGE_RATE_REMINDER_ENABLED` | 汇率定时推送总开关，默认 `true`，仍需群内 `汇率 开启` |
| `EXCHANGE_RATE_DB_PATH` | 汇率 SQLite 缓存与群计划，默认 `data/exchange_rate.sqlite3` |
| `EXCHANGE_RATE_PROVIDER` | 汇率固定来源，默认 `CFETS`，也可选择 `ECB` |
| `RSS_IMAGE_SYNC_ENABLED` | 内部图片 API 开关，默认 `false` |
| `RSS_IMAGE_SYNC_TOKEN` | API 独立 Bearer Token；启用时不能为空 |

部署前请确认每个 RSSHub 实例都能处理 X 请求。超管在群内发送 `X负载` 查看分配和健康状态，使用 `X负载 停用 2`、`X负载 启用 2` 控制对应实例。编号按当前配置顺序从 1 开始，空项和重复地址不占编号。详见 [RSSHub 实例轮询与故障切换](rss.md#rsshub-实例轮询与故障切换)。

nsybot 只能观察 RSSHub 的响应。若多台实例共用同一 X 账号，均匀分配到实例也可能集中到该账号。若希望按账号定位问题，请在部署记录中保留各实例与账号的对应关系。

切换服务前请确认对应的密钥或本地模型服务可用。修改翻译服务后重启进程，新请求按配置翻译，已缓存的有效译文仍会复用。

未使用的可选配置应清空或删除示例占位值，例如 `TARGET_GROUP_OPENID`、`UT_URL`、`DETECT_URL`、`GROUP_CQU_EF`。群与成员身份使用官方 OpenID；本群所有成员可订阅，超管负责全局管理。

## 本地运行

在 Debian 或 Ubuntu 上运行时，请安装 `fonts-noto-cjk`、`fonts-noto-color-emoji` 和 `libfribidi0`。macOS 可直接使用系统冬青黑体 GB 和 Apple Color Emoji。所需字体缺失时，RSS 正文会改用分页文字发送。

建议使用 Python 3.12，与 Docker 镜像一致，并确认 Python 使用的 SQLite 至少为 3.43（`python -c 'import sqlite3; print(sqlite3.sqlite_version)'`）。在项目根目录执行：

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
mkdir -p data
cp .env.example .env.prod
```

填写 `.env.prod`，并将数据库地址改为相对本地路径：

```dotenv
SQLALCHEMY_DATABASE_URL=sqlite+aiosqlite:///data/db.sqlite3
```

创建 `.env`，选择运行环境：

```dotenv
ENVIRONMENT=prod
```

应用迁移后启动：

```bash
nb orm upgrade
python run.py
```

也可使用 `nb run` 启动。开发时复制 `.env.example` 为 `.env.dev`，填写本地配置与数据库地址，并将 `.env` 中的环境改为 `ENVIRONMENT=dev`。

## 首次使用

- RSS：超管按 [RSS 使用指南](rss.md) 使用 `增加平台` 配置平台、`增加用户` 添加可访问用户，再在目标群订阅。
- 生日：按 [生日插件说明](birthday.md#启用) 导入预设、设置原群名并订阅标签。
