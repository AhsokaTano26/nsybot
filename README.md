# nsybot

基于 NoneBot2 的 QQ 官方机器人，将 RSS 更新推送到群聊，并提供生日提醒与日元汇率日报。

[快速开始](#快速开始) · [使用文档](#文档) · [Docker 镜像](https://hub.docker.com/r/tano26/nsybot/tags)

## 功能

- **RSS 采集与推送**全天刷新账户列表中的全部账号，再按订阅分群推送。X 请求在可用的 RSSHub 实例间[轮询并自动切换](docs/rss.md#rsshub-实例轮询与故障切换)。超管用 `X负载` 查看和调整实例，QQ 运维群接收实例故障与恢复报告，Kuma 监控整体可用性。
- **群内管理**：订阅选择面板、批量订阅，以及各群独立的推送设置。
- **[RSS 正文卡片](docs/rss.md#正文与图片投递)** 覆盖自动推送和手动查询。默认仅译文，可按群切换仅原文或原文加译文。配图逐张发送，「查看原文」链接默认关闭，可按群开启。翻译默认使用 DeepSeek，文章与译文本地缓存。
- **内部图片同步**：完整缓存已采集的 RSS 条目，无群订阅的账号也持续更新；供同一 VPS 上独立部署的 aiaibot 通过 Token 鉴权与游标分页拉取图片元数据。
- **生日提醒**：按标签订阅，每天北京时间 23:00 提醒手动修改或恢复群名称，并给出完整建议昵称；超管可引用富文本发送生日语录到其他生日订阅群。
- **日元汇率**：各群独立开关，5 分钟后首报，此后每天北京时间 12:00 发送 JPY-CNY 汇率及近 7 日图表；SQLite 共用缓存，图表仅在内存生成，也可单次查询。

## 快速开始

准备 Docker Compose 和 QQ 官方机器人账号：

```bash
git clone https://github.com/AhsokaTano26/nsybot.git
cd nsybot
mkdir -p data
cp .env.example .env.prod
```

按 [部署说明](docs/deployment.md) 填写 `.env.prod` 中的 QQ 凭据、RSSHub 和翻译配置，然后启动：

```bash
docker compose up -d
docker compose logs -f nonebot
```

首次使用，在群内 @ 机器人发送 `帮助`。RSS 需先配置平台与可访问用户；生日插件的启用步骤见下方文档。

## 文档

| 文档 | 内容 |
| --- | --- |
| [部署说明](docs/deployment.md) | Docker、本地运行、开发与环境配置 |
| [QQ 官方 Bot 接入](docs/qq-official-bot.md) | 凭据、WebSocket / Webhook、OpenID 与权限 |
| [RSS 使用指南](docs/rss.md) | 平台配置、订阅命令、群组设置与管理命令 |
| [状态机与数据流转图](docs/rss-architecture.md) | 六张矢量图：采集、入库补偿、QQ 投递、图片同步与 Kuma 通知 |
| [性能与资源预算](docs/performance.md) | 20 分钟采集、300 MB 容器限制、业务状态与验证方法 |
| [内部图片同步 API](docs/image-sync.md) | 全量缓存、增量与历史拉取、Token 鉴权及 Docker 内网接入 |
| [生日提醒](docs/birthday.md) | 启用、订阅、昵称格式与提醒规则 |
| [日元汇率](docs/exchange-rate.md) | 群开关、单次查询、中午日报与 SQLite 缓存 |
| [生日数据导入](docs/birthday-import-commands.md) | 批量导入命令与关联标签 |
| [生日数据核查](docs/birthday-data-audit.md) | 角色与声优生日的核查结果和来源 |

## 致谢

[NoneBot2](https://github.com/nonebot/nonebot2) · [RSSHub](https://github.com/DIYgod/RSSHub) · [bot_tools](https://github.com/AhsokaTano26/bot_tools) · [QQ 开放平台](https://bot.q.qq.com/wiki/develop/api-v2/) · [百度机器翻译](https://cloud.baidu.com/doc/API/index.html) · [CQU Lanunion](https://baike.baidu.com/item/重庆大学蓝盟/18227014)
