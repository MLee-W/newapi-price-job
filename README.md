# 分组价格监控后台

这是把 `mofang_ratio_monitor.sh` 改造成的 Python Web 管理程序。程序保留原脚本里已验证的 New API 调用方式：

- 上游分组：`GET /api/user/self/groups`
- 目标配置：`GET /api/option/` 读取 `GroupRatio`
- 目标同步：`PUT /api/option/` 写回 `GroupRatio`
- 公告同步：`PUT /api/option/` 写入 `Notice`

## 快速启动

```bash
python app.py
```

指定端口：

```bash
python app.py --port 9000
```

或使用环境变量：

```bash
PORT=9000 python app.py
```

首次部署没有默认管理员密码。打开网页后会进入初始化向导，由你设置管理员账号和密码。

```text
http://127.0.0.1:8000
```

## 文档

- [安装教学 Markdown](docs/install.md)
- [使用教学 Markdown](docs/usage.md)
- [安装教学 HTML](docs/install.html)
- [使用教学 HTML](docs/usage.html)

## Docker 一键部署

推荐使用 Compose：

```bash
docker compose up -d --build
```

默认访问：

```text
http://服务器IP:8000
```

自定义宿主机端口：

```bash
WEB_PORT=9000 docker compose up -d --build
```

无人值守部署时，可通过环境变量自动初始化管理员：

```bash
ADMIN_USER=admin ADMIN_PASSWORD='your-strong-password' WEB_PORT=9000 docker compose up -d --build
```

也可以使用普通 Docker：

```bash
docker build -t ratio-monitor .
docker run -d --name ratio-monitor \
  -p 9000:8000 \
  -v ratio-monitor-data:/app/data \
  -e ADMIN_USER=admin \
  -e ADMIN_PASSWORD='your-strong-password' \
  ratio-monitor
```

## 常用环境变量

复制 `.env.example` 为 `.env` 后，程序启动时会自动读取。

```text
HOST=0.0.0.0
PORT=8000
DATA_DIR=./data
ADMIN_USER=
ADMIN_PASSWORD=
SECRET_KEY=change-this-to-a-long-random-string
INTERVAL_SECONDS=300
```

`ADMIN_USER` 和 `ADMIN_PASSWORD` 留空时，网页会显示首次部署向导。

## 功能

- 管理后台登录和首次部署初始化
- 多平台配置，支持不同 URL、Token、用户 Header、认证模式
- 多规则映射，上游分组到目标分组可自定义
- 加价倍率、步进、取整方式可自定义
- 平台和规则快捷启停
- 手动执行、预演执行、后台定时执行
- 公告 Notice 同步，支持开头追加、末尾追加、完整替换
- 公告变量：`{target_ratio}`、`{upstream_ratio}`、`{ratio:目标分组名}`
- SMTP 邮件提醒和测试邮件
- SQLite 持久化配置、倍率基线、运行日志

## 数据文件

默认数据保存在：

```text
data/monitor.db
```

备份这个 SQLite 文件即可备份后台配置、运行日志和倍率基线。
