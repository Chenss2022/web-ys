# 影视仓网页版 · Docker 部署（端口 8955）

## 一、先停掉之前的 apprj_relay.py

前台运行：按 `Ctrl+C`。

后台运行：

```bash
# 查看占用 8955 的进程
ss -ltnp | grep ':8955'

# 结束旧的 apprj_relay
pkill -f 'apprj_relay.py'

# 或者直接按端口杀
fuser -k 8955/tcp
```

确认 8955 已释放：

```bash
ss -ltnp | grep ':8955'
```

## 二、上传并启动容器

上传 `影视仓网页版_Docker部署.zip` 到服务器，例如 `/opt/ysc-web`：

```bash
mkdir -p /opt/ysc-web
cd /opt/ysc-web
unzip 影视仓网页版_Docker部署.zip
```

### 方式 A：直接用现成镜像（推荐，服务器拉不到 Docker Hub 也能用）

再上传 `ysc-web_8955_amd64.tar` 到同一目录：

```bash
docker load -i ysc-web_8955_amd64.tar
docker run -d --name ysc-web --restart unless-stopped -p 8955:8955 ysc-web:8955
```

### 方式 B：本地构建

```bash
# 国内服务器建议指定镜像源
BASE_IMAGE=docker.m.daocloud.io/library/python:3.11-slim docker compose up -d --build
```

或者：

```bash
docker build --build-arg BASE_IMAGE=docker.m.daocloud.io/library/python:3.11-slim -t ysc-web:8955 .
docker run -d --name ysc-web --restart unless-stopped -p 8955:8955 ysc-web:8955
```

## 三、验证

```bash
curl http://127.0.0.1:8955/ping
curl 'http://127.0.0.1:8955/apprj/api?path=%2Fv3%2Ftype%2Ftop_type'
docker ps --filter name=ysc-web
```

浏览器打开：

```
http://47.120.60.156:8955
```

阿里云安全组放行入方向 TCP 8955（之前如果已放行则无需再改）。

## 四、常用命令

```bash
docker logs -f ysc-web       # 看日志
docker restart ysc-web       # 重启
docker stop ysc-web          # 停止
docker rm -f ysc-web         # 删除容器
```
