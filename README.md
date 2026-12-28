# YouTube 视频下载与交付工作台

基于 Flask 的批量下载服务，支持客户任务、多实例协作、账号登录与实例绑定、下载进度、文件交付和计费。下载固定使用 yt-dlp 和账号池，客户可任选字幕、无声视频、纯音频、音视频成品、封面图和视频信息。

日常流程：**创建任务 → 设置交付要求 → 添加视频 → 选择实例并开始下载 → 核对交付与账单**。账号从新增或导入开始，每个账号只保留一份当前 Cookie；再次登录成功会替换旧凭据。

完整说明从 [文档导航](docs/README.md) 进入。常用入口：[部署](docs/deployment/docker.md) · [任务操作](docs/guides/tasks.md) · [账号管理](docs/guides/accounts.md) · [交付内容](docs/guides/delivery.md) · [故障恢复](docs/operations/recovery.md)。

## Docker 部署

正式部署只保留两种方式，均使用 MySQL 和 Redis：

| 场景 | 编排文件 | 环境模板 |
| --- | --- | --- |
| 应用 + MySQL + Redis 一起部署 | `compose.local.yaml` | `.env.local.example` |
| 连接远程 MySQL + Redis | `compose.remote.yaml` | `.env.remote.example` |

全新服务器一起部署示例；已有 `.env` 请直接编辑：

```bash
cp .env.local.example .env
# 填写数据库密码、账号加密密钥，并调整端口和视频目录
python scripts/build_images.py runtime
python scripts/build_images.py app
docker compose -f compose.local.yaml config --quiet
docker compose -f compose.local.yaml up -d
```

`runtime` 只在首次部署或系统、Python 依赖变化时构建；日常发布先升级 `VERSION`，再只构建 `app`。远程方案换用对应模板和编排，填写 `MYSQL_*`、`REDIS_URL`。浏览器、FFmpeg、Node.js 和 Mihomo 位于运行时基础镜像。首次设置、访问地址、版本升级、保留原数据卷、立即停止更新及备份步骤见 [部署手册](docs/deployment/docker.md)。

## 本地开发

需要 Python 3.13+、FFmpeg、Node.js 或 Deno。

工作区统一使用 Vue：任务中心 `/jobs`（含视频、文件和账单查看）、下载工作台 `/workbench`、执行日志 `/logs`、实例设置 `/settings`、账号 `/accounts`、实例 `/instances`、代理 `/proxy` 和部署 `/deployment`。登录使用 `/login`，本机部署恢复使用 `/setup`，任务详情使用 `/jobs/<任务编号>`。本机运行前需用 Node.js 22.12+ 在 `frontend/` 执行 `npm.cmd ci`、`npm.cmd run build`；Docker 自动打包。未构建时返回构建提示，不运行旧界面。

在「任务中心 → 新增任务」选择「Hugging Face」，配置源 Bucket 和保存方式。在「下载工作台」或「下载实例」为实例选择任务，再到「下载工作台」启动。文件并发在各台实例的「实例设置」中维护。[数据集交付](docs/guides/dataset-delivery.md)

开发阶段只维护当前结构和配置，不执行旧数据升级，详见[当前数据合同](docs/development/current-schema.md)。

安装后端依赖，在 `.env` 配置数据库和 Redis 后运行：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
.\.venv\Scripts\python.exe app.py
```

默认打开 `http://127.0.0.1:5000/setup`，使用终端中的部署设置访问码配置实例；管理账户在 `/login` 初始化。代码职责与配置维护见 [项目结构](docs/development/project-layout.md)、[配置说明](docs/development/configuration.md)，测试入口见 [验证脚本](scripts/verify/README.md)。

仅保留近期仍有用的[发布与检查记录](docs/archive/README.md)，旧方案和重复总结不再存放仓库。项目仅处理用户有权下载的内容。
