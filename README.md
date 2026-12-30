# iptv-panel

一个容器托管多个 .py 流媒体脚本的管理面板: 上传/远程拉取脚本、启停、
看日志、复制订阅地址。脚本以 `python3 -u 脚本.py 端口` 方式运行
(`cmg.py` 例外, 用 `--host/--port` 参数)。

## 部署

镜像由 GitHub Actions 构建并推送到 GHCR, NAS 不用本地构建:

```bash
mkdir iptv-panel && cd iptv-panel
curl -O https://raw.githubusercontent.com/quietmodem/iptv-panel/main/docker-compose.yaml
docker compose up -d
```

浏览器打开 `http://NAS-IP:8999`。面板密码: 在 `docker-compose.yaml`
里设置 `PANEL_PASSWORD`, 或不设置——首次启动自动生成并保存在
`data/.panel_password` 文件里; 设为 `none` 则免登录 (仅限局域网)。
脚本、配置、日志都在 `data/` 目录。

## 更新

```bash
docker compose pull
docker compose up -d
```

`data/` 不进仓库也不进镜像, 更新不影响已有脚本和配置。

## 从旧版迁移

把旧目录的 `scripts/`、`config.json`、`logs/` 拷进 `data/` 目录,
停掉旧容器, 再 `docker compose up -d`。旧配置兼容: 没有 `enabled`
字段的脚本开机自动启动; 在面板里手动停止的脚本, 重启面板后不会再被拉起。

## 特性

- 崩溃自动重启, 退避 2→5→15→30→60 秒, 稳定运行 60 秒后退避清零
- 端口健康检查: 进程活着但端口连续无响应判定卡死并重启
  (`PANEL_HEALTHCHECK=0` 可关)
- 停止时杀整个进程组, 脚本拉起的子进程不留孤儿
- 日志追加写 + 1MB 轮转, 不再每行全量重写
- 密码/密钥走环境变量或本地生成文件, 不硬编码; 日志需登录查看;
  表单 CSRF 校验; 上传/下载文件名消毒; 重复端口拦截
- 依赖在镜像构建期按 `requirements.txt` 锁定版本安装,
  容器启动不再联网 pip install

## 注意

面板能上传并执行任意 .py, 等同容器内代码执行权限。
**不要把 8999 端口映射到公网**, 只在局域网/VPN 内使用。
