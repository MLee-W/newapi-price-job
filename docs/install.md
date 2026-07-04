# 安装教学

## 项目声明

本项目是面向开源项目 [QuantumNous/new-api](https://github.com/QuantumNous/new-api) 的小型协助工具，仅用于学习交流。

使用前提：

- 监控上游必须是基于 `QuantumNous/new-api` 搭建的平台。
- 本地目标端也必须是基于 `QuantumNous/new-api` 搭建的平台。
- 本工具依赖 New API 的管理接口读取上游分组倍率，并写入本地平台的 `GroupRatio` 与可选的 `Notice`。
- 本项目不是 `QuantumNous/new-api` 官方项目，也不提供任何上游账号、密钥、额度或商业服务。
- 请确保你拥有上游和本地平台的合法管理权限，并遵守相关服务条款、法律法规与开源协议。

## 目录结构

```text
68-newapi-price-job/
├─ app.py                 # Web 程序主文件
├─ docker-compose.yml     # Docker Compose 一键部署
├─ Dockerfile             # Docker 镜像构建文件
├─ .env.example           # 环境变量示例
├─ run.ps1                # Windows 快速启动脚本
├─ run.sh                 # Linux/macOS 快速启动脚本
├─ data/                  # SQLite 数据目录，首次启动后自动生成
└─ docs/                  # 安装与使用文档
```

## 部署方式一：本地 Python 启动

### 1. 准备环境

需要 Python 3.10 或更高版本。当前项目没有第三方 Python 依赖，直接运行即可。

检查版本：

```bash
python --version
```

Windows 如果 `python` 不可用，可以尝试：

```bash
py --version
```

### 2. 启动服务

在项目目录运行：

```bash
python app.py
```

默认监听：

```text
http://127.0.0.1:8000
```

### 3. 自定义端口

命令行方式：

```bash
python app.py --port 9000
```

环境变量方式：

```bash
PORT=9000 python app.py
```

Windows PowerShell：

```powershell
$env:PORT="9000"
python .\app.py
```

### 4. 首次初始化管理员

首次部署没有默认管理员账号密码。打开网页后会进入初始化向导，你需要填写：

- 管理员账号
- 管理员密码
- 确认密码

完成后会自动登录后台。

如果旧版本数据库里还存在 `admin / admin123` 默认账号，程序会强制进入初始化向导，要求重新设置管理员。

## 部署方式二：使用 `.env`

复制示例文件：

```bash
cp .env.example .env
```

Windows PowerShell：

```powershell
Copy-Item .env.example .env
```

常用配置：

```text
HOST=0.0.0.0
PORT=8000
DATA_DIR=./data
ADMIN_USER=
ADMIN_PASSWORD=
SECRET_KEY=change-this-to-a-long-random-string
SCHEDULER_ENABLED=1
INTERVAL_SECONDS=300
```

说明：

- `ADMIN_USER` 和 `ADMIN_PASSWORD` 留空：启动后进入网页初始化向导。
- `ADMIN_USER` 和 `ADMIN_PASSWORD` 都填写：首次启动时自动创建管理员，适合无人值守部署。
- `PORT`：容器内或本地程序监听端口。
- `WEB_PORT`：Docker Compose 的宿主机映射端口。
- `DATA_DIR`：数据库目录，默认 `./data`。

## 部署方式三：Docker Compose

### 1. 默认部署

```bash
docker compose up -d --build
```

访问：

```text
http://服务器IP:8000
```

首次访问会进入初始化向导。

### 2. 自定义宿主机端口

例如宿主机开放 `9000`：

```bash
WEB_PORT=9000 docker compose up -d --build
```

访问：

```text
http://服务器IP:9000
```

Windows PowerShell：

```powershell
$env:WEB_PORT="9000"
docker compose up -d --build
```

### 3. Docker 无人值守初始化管理员

```bash
ADMIN_USER=admin ADMIN_PASSWORD='your-strong-password' docker compose up -d --build
```

同时自定义端口：

```bash
ADMIN_USER=admin ADMIN_PASSWORD='your-strong-password' WEB_PORT=9000 docker compose up -d --build
```

建议将这些变量写入 `.env`：

```text
WEB_PORT=9000
PORT=8000
ADMIN_USER=admin
ADMIN_PASSWORD=your-strong-password
SECRET_KEY=please-change-to-a-long-random-string
```

然后执行：

```bash
docker compose up -d --build
```

### 4. 查看日志

```bash
docker compose logs -f
```

### 5. 停止服务

```bash
docker compose down
```

### 6. 保留数据

Compose 使用命名卷保存数据库：

```text
ratio-monitor-data:/app/data
```

停止容器不会删除数据。若你删除 volume，后台配置、日志、倍率基线也会被删除。

## 部署方式四：普通 Docker

构建镜像：

```bash
docker build -t newapi-price-monitor .
```

运行容器：

```bash
docker run -d --name newapi-price-monitor \
  -p 9000:8000 \
  -v newapi-price-monitor-data:/app/data \
  newapi-price-monitor
```

自动初始化管理员：

```bash
docker run -d --name newapi-price-monitor \
  -p 9000:8000 \
  -v newapi-price-monitor-data:/app/data \
  -e ADMIN_USER=admin \
  -e ADMIN_PASSWORD='your-strong-password' \
  -e SECRET_KEY='please-change-to-a-long-random-string' \
  newapi-price-monitor
```

访问：

```text
http://服务器IP:9000
```

## 反向代理建议

生产环境建议使用 Nginx、Caddy、宝塔反向代理等方式提供 HTTPS。

Nginx 示例：

```nginx
server {
    listen 80;
    server_name monitor.example.com;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

## 防火墙

如果部署在服务器上，请确保放行宿主机端口，例如 `8000` 或你自定义的 `WEB_PORT`。

Linux 常见命令：

```bash
ufw allow 8000/tcp
```

云服务器还需要在安全组中放行对应端口。

## 数据备份

默认 SQLite 数据库位置：

```text
data/monitor.db
```

Docker Compose 默认在 volume：

```text
ratio-monitor-data
```

建议定期备份数据库。它包含：

- 平台配置
- 规则配置
- 管理员配置
- 运行日志
- 上游倍率基线

## 升级流程

本地 Python：

```bash
停止旧服务
替换 app.py / docs / Dockerfile 等文件
python app.py
```

Docker Compose：

```bash
docker compose down
docker compose up -d --build
```

程序启动时会自动执行数据库迁移，不需要手动改表。

## 常见问题

### 打开后为什么不是登录页，而是初始化页？

这是正常行为。首次部署没有默认账号密码，需要先创建管理员。

### Docker 怎么改端口？

使用 `WEB_PORT`：

```bash
WEB_PORT=9000 docker compose up -d
```

### 忘记管理员密码怎么办？

如果仍能进入后台，可以在“设置”里修改。若完全无法登录，需要手动处理 SQLite 数据库中的管理员配置，或备份数据后重建数据库。

### 为什么不能监控其他系统？

本工具只适配 `QuantumNous/new-api` 的接口结构。上游和本地端都必须是该项目搭建的平台，否则接口字段、鉴权方式、配置项结构可能不兼容。
