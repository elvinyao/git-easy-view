# Git Easy View

面向团队的多仓库在线 GitLab 交付控制塔（Delivery Control Tower）。把多个 GitLab 仓库放进同一个项目看板，直接回答四个问题：**哪些分支/CI/MR 需要处理、主干比线上多了什么、某个改动上线了吗、这次发布进行到哪一步**。

技术栈为 Python 3.13、FastAPI / Jinja / jQuery、SQLite 与轻量无 Blob 裸仓库缓存（`--filter=blob:none`）；单容器运行，只需要 Docker，无需数据库服务或 Node 构建。应用对 GitLab 严格只读，不执行合并、推送或部署，详细代码 Diff 与操作通过外链直达 GitLab。

## 30 秒开始

```bash
./gev up
```

打开 [http://127.0.0.1:8766](http://127.0.0.1:8766)。第一次访问会让你在浏览器里创建管理员，然后按「三步完成配置」连接仓库来源、创建项目、导入仓库。

只想先看看效果，可以在全新的本地实例上导入示例数据（账号密码在 `runtime/demo-access.json`）：

```bash
./gev seed
```

## 常用命令

所有操作都通过仓库根目录的 `./gev`，完整列表见 `./gev help`。

```bash
./gev up --no-build
./gev stop
./gev start
./gev status
./gev logs
./gev backup
./gev test -q
```

| 命令 | 作用 |
|---|---|
| `./gev up` | 生成配置、构建镜像、迁移数据库并启动；更新代码后重复执行，密钥、数据和账号都会保留 |
| `./gev upgrade` | 一条命令完成自动备份 → 拉取新版本 → 迁移数据库 → 健康检查，失败时提示 `restore` 回滚命令 |
| `./gev up --no-build` | 源码未改动时快速重新部署 |
| `./gev stop` / `start` / `restart` | 停止、启动、重启（保留容器与数据卷） |
| `./gev status` / `logs` | 查看健康状态与实时日志 |
| `./gev down` | 移除容器、保留数据卷（拒绝 `-v`，避免误删数据库） |
| `./gev backup [目录]` / `restore 目录` | 在线备份 SQLite 与配套密钥；恢复前先 `./gev stop` |
| `./gev create-admin 用户名` | 不经浏览器，在终端创建管理员 |
| `./gev test` | 运行源码测试 |

生产实例在命令前加 `-p`，使用独立的配置、数据卷和端口 8767，并需另配 HTTPS 反向代理；首次设置需要 `./gev -p setup-code` 输出的设置码：

```bash
./gev -p up --wait-timeout 300
./gev -p setup-code
```

需要 HTTP/HTTPS 出站代理或公司 CA 时，先执行 `./gev up --init` 生成配置文件再部署，见[代理与公司 CA 指南](deploy/README.md)（[日本語](deploy/README.ja.md) · [English](deploy/README.en.md)）。

## 核心功能

- **全局搜索「它上线了吗」（`/search`）**：顶部搜索框支持粘贴提交哈希、分支名或 GitLab MR 编号（如 `!12`），按一条链展示：`是否已进主干 → 是否已进发布分支 → 属于哪个发布计划 → 是否已上线、哪天上线`。
- **项目总览（`/projects/{id}`）**：单表横向对比多个 GitLab 仓库的线上版本（含 GitLab 环境来源）、默认主干、发布分支、活跃 MR / 功能分支（含 CI 流水线红绿灯、Draft/冲突/审批状态）及同步状态（支持 Webhook 实时状态）。
- **需要处理（`/projects/{id}/attention`）与主动通知 Webhook**：汇总同步失败、主干/发布分支 CI 失败、超期计划、未合回主干的发布分支、存在冲突或 CI 失败的活跃 MR、可清理分支与 90 天停滞分支；支持兼容 Slack、Teams、飞书的 Webhook 自动推送每日摘要与告警。
- **未上线变更（`/projects/{id}/unreleased`）**：对比每个仓库的线上版本与默认主干，列出尚未上线的提交和已合并 MR（`!iid`），提供一键直达 GitLab 原生 Diff 对比的链接。
- **发布与线上版本（`/projects/{id}/releases`）**：创建多仓库发布计划、固定版本、核验 MR 合入与生产环境部署；优先自动同步 GitLab Environments/Deployments 识别线上版本，同时保留 Tag 规则、CI `POST /api/deployments` 回写及手动登记与回滚历史。
- **GitLab Webhook 实时增量驱动（`POST /api/webhooks/gitlab/{connection_id}`）**：支持 Push、Tag push、Merge request、Pipeline 和 Deployment Webhook，按事件范围增量合并刷新，并保留后台低频定时兜底对账。
- **系统状态（`/admin/status`）**：展示后台任务进程（worker）心跳、GitLab Webhook 接收状态、失败任务、连接令牌错误与无 Blob 缓存目录磁盘空间。
- **访问控制与实例时区**：默认匿名只读；管理员可在管理工作台开启「登录后才能查看」并配置实例级时区、生产环境匹配规则与全局默认同步/角色前缀。
- **三语界面**：简体中文、日本語、English（侧边栏随时切换）。

## 文档 / ドキュメント / Documentation

| 语言 | 用户说明 | 开发说明 | 部署与运维 |
|---|---|---|---|
| 简体中文 | [用户指南](docs/zh-CN/user-guide.md) | [开发指南](docs/zh-CN/development.md) | [部署指南](docs/zh-CN/docker-deployment.md) |
| 日本語 | [ユーザーガイド](docs/ja/user-guide.md) | [開発ガイド](docs/ja/development.md) | [デプロイ・運用](docs/ja/docker-deployment.md) |
| English | [User guide](docs/en/user-guide.md) | [Development guide](docs/en/development.md) | [Deployment and operations](docs/en/docker-deployment.md) |

三语文档总入口：[docs/README.md](docs/README.md)。开发约定见 [AGENTS.md](AGENTS.md)。

## 开发与验证

```bash
./gev test -q
./gev compose run --rm --no-deps tools python -I .agent/check-installed.py
bash .agent/run.sh python .agent/check-docs.py
./gev compose build browser
./gev compose run --rm --no-deps -e GEV_SCALE=1 tools python -m pytest tests/test_scale.py -q -s
./gev compose run --rm -e GEV_E2E=1 browser python -m pytest tests/test_e2e.py -q
```

前三条分别是源码测试、安装包检查和文档一致性校验；后三条是可选的规模测试与 Chromium 端到端测试。
