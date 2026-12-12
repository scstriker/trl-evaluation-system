# TRL 评价系统 Cloudflare 降级替代方案

**先解决访问，再决定是否迁移托管。** 有一台可运行 Docker 的电脑，就能用临时网址联调。需要固定网址时，优先使用 Cloudflare Tunnel。只有确实没有常开主机时，才把 Django 放到 Cloudflare Containers，配托管 PostgreSQL 和私有 R2。

本文以 [PR #2 合并点](https://github.com/scstriker/trl-evaluation-system/commit/0bb8828c506de5be976011dc154b3395e00fdced) 为基线。现有仓库可手工接入隧道。自动配置、后台出具和云端托管属于新分支的开发范围。尚未连接真实 Cloudflare 账号或发布公网地址。

## 根据现在的条件选路线

| 手头条件 | 推荐做法 | 能办什么 | 代价 |
| --- | --- | --- | --- |
| Linux 主机可接收入站 80、443 | [机构服务器直连](机构服务器分步上线指南.md)，Cloudflare 仅 DNS | TRL 全流程、邮件、Word 和 PDF | 维护一台主机和备份 |
| 有电脑，暂缺服务器、域名或单位发信配置 | [临时网址试用](#临时网址试用) | 用虚构数据试注册、审核、评审与下载 | 关机即中断，网址会变。无 SMTP 时手工设置测试密码，不能验收收件。 |
| 有常开的 Docker 主机和托管域名，不能开放入站端口 | [固定域名接入](#固定域名接入) | 复用原库、权限、文件和单位邮箱 | 主机仍须在线。流量经过 Cloudflare，需验证大文件与长请求。 |
| 没有常开主机，需要持续对外办理 | [托管替代](#托管替代) | 完成适配后可保留 Django 业务，先交付 Word，PDF 延后补齐 | 需要付费计算、外部托管 PostgreSQL 和存储改造 |

## 临时网址试用

[Quick Tunnel](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/) 可临时生成 `trycloudflare.com` 地址，适合用同一台电脑和手机验证外网访问。地址可从公网访问，只使用测试数据。以下命令供 Linux 或已接入 Docker Desktop 的 WSL Bash 使用。请先进入项目目录，使用一个全新的 `trltrial` 测试环境。打开两个终端。

### 1. 终端一准备独立配置

```bash
umask 077
mkdir -p .qa
if [ ! -e .qa/trltrial.env ]; then
  cat > .qa/trltrial.env <<EOF
TRL_DOMAIN=trial.invalid
DJANGO_SECRET_KEY=$(openssl rand -hex 48)
POSTGRES_PASSWORD=$(openssl rand -hex 48)
SMTP_HOST=smtp.invalid
SMTP_PORT=465
SMTP_USER=trial@example.invalid
SMTP_PASSWORD=unused
EOF
fi
trial() {
  docker compose -p trltrial --env-file .qa/trltrial.env -f compose.yaml "$@"
}
trial config --quiet
trial build init
trial up -d db
```

这里使用隔离的数据库卷和附件卷。`.invalid` 是占位地址，暂时只启动数据库，以便创建 Docker 网络。后续若重新打开终端，需要重新定义 `trial` 函数。沿用同一个环境文件才能连接之前的测试库。现有 Compose 文件在同一 Docker 主机共用镜像标签 `trl-evaluation:local`，试用时选择开发电脑，避免影响正式主机下一次重建。

### 2. 终端二获取临时地址

```bash
docker run --rm --name trl-quick --network trltrial_default \
  cloudflare/cloudflared:latest tunnel --no-autoupdate --url http://web:8000
```

保持终端二运行。复制日志中的随机主机名，例如 `abc-def.trycloudflare.com`。此时 `web` 尚未启动，等下一步完成后再访问。

### 3. 终端一启动应用

用编辑器把 `.qa/trltrial.env` 第一行改为 `TRL_DOMAIN=实际随机主机名`，去掉 `https://` 和路径。随后执行下列命令。

```bash
trial up -d web
trial ps -a
trial logs --tail=40 init web
trial exec web python manage.py createsuperuser
```

等 `web` 健康后打开随机网址的 `/login/`。这个模式只启动 `db`、`init` 和 `web`，不占用主机 80、443，也不启动定时检查和发信任务。机构创建三个测试专家后，从专家库确认用户名，逐个执行 `trial exec web python manage.py changepassword 实际用户名`。企业使用注册时设置的密码，由机构审核后登录。

按[上线指南](机构服务器分步上线指南.md)第六步核对页面和权限，邮件和期限提醒留到正式配置后验证。新网址出现时更新 `TRL_DOMAIN` 并执行 `trial up -d web`。浏览器需要重新登录。

### 4. 收回临时地址

在终端二按 Ctrl+C 结束隧道，再在终端一执行 `trial down`。默认保留卷。试用库积压的测试通知不得接入真实发信服务，正式部署使用独立的项目名和空库。

## 固定域名接入

适合机构已有服务器但没有公网 IP，或入站端口受限的情况。浏览器访问固定 HTTPS 域名，Cloudflare 将请求经隧道转发给同一 Docker 网络里的 `web:8000`。主机主动连出，PostgreSQL、报告文件和 SMTP 都沿用机构原配置。

### 1. 确认主机与网络

按[上线指南](机构服务器分步上线指南.md)准备代码、独立 `.env` 和真实 SMTP。首次测试选择没有现存 A、AAAA 或 CNAME 记录的子域名。设置 `TRL_DOMAIN` 为该主机名。允许 `cloudflared` 出站连接 Cloudflare 的 7844 端口，UDP 用于 QUIC，TCP 用于 HTTP/2。[出口要求](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/configure-tunnels/tunnel-with-firewall/)

```bash
docker compose config --quiet
docker compose build init
docker compose up -d web worker
docker compose ps -a
```

这组命令会自动带起数据库与初始化任务，省略 `gateway`。已有直连服务时，先用独立测试环境演练。切换已有库时保持原项目名、密钥和文件卷，先备份并停原 `gateway`，避免并存两个入口。后续启动仍明确指定 `web worker`，直接执行 `docker compose up -d` 会把 Caddy 也启动。

### 2. 建立命名隧道并保存令牌

在 Cloudflare 控制台进入 **Networking → Tunnels → Create a tunnel**，选择 `cloudflared`，命名为 `trl-test`。控制台给出的安装命令中只取令牌值。在服务器执行下面的命令，粘贴令牌后回车。不要把整条安装命令存入文件。[控制台建隧道](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/get-started/create-remote-tunnel/)

```bash
umask 077
mkdir -p "$HOME/.config/trl"
read -r -s -p 'Tunnel token > ' token
printf '%s' "$token" > "$HOME/.config/trl/tunnel.token"
unset token
chmod 600 "$HOME/.config/trl/tunnel.token"
```

使用支持 [`--token-file`](https://developers.cloudflare.com/tunnel/reference/run-parameters/#token-file) 的 `cloudflared` 版本，最低为 2025.4.0。以下示例首次拉取后记录镜像摘要，升级时保留上次可用的摘要。

```bash
docker pull cloudflare/cloudflared:latest
image=$(docker image inspect cloudflare/cloudflared:latest --format '{{index .RepoDigests 0}}')
printf '%s\n' "$image"
network=$(docker inspect "$(docker compose ps -q web)" --format '{{range $name, $net := .NetworkSettings.Networks}}{{$name}}{{end}}')
docker run -d --name trl-tunnel --restart unless-stopped \
  --network "$network" --user "$(id -u):$(id -g)" \
  --mount "type=bind,src=$HOME/.config/trl/tunnel.token,dst=/run/trl.token,readonly" \
  "$image" tunnel --no-autoupdate run --token-file /run/trl.token
docker logs --tail 30 trl-tunnel
```

上述网络读取命令适用于仓库当前的单一默认网络。等待控制台显示连接健康。临时隧道和命名隧道都将 `web` 作为服务名，容器中的 `localhost` 只指向连接器自身。

### 3. 绑定固定网址

在隧道的 **Routes → Add route → Published application** 选择与 `TRL_DOMAIN` 一致的域名。类型选 **HTTP**，服务填 `web:8000`。保留外部 Host，确保应用收到正确的 [`X-Forwarded-Proto`](https://developers.cloudflare.com/fundamentals/reference/http-headers/#x-forwarded-proto)。检查域名证书已生效，HTTP 请求应跳转到 HTTPS。

首轮对该主机名设置 [Bypass cache](https://developers.cloudflare.com/cache/how-to/cache-rules/examples/bypass-cache-on-cookie/)。登录响应、验证码、机构印章、评审材料、归档和下载始终由 Django 按权限提供。后续只给带内容哈希的 `/static/` 文件单独启用缓存。避免将 `/captcha.svg` 当作静态图复用。

### 4. 验收和回退

| 现象或测试 | 处置与通过标准 |
| --- | --- |
| 502、400 或循环跳转 | 先查 `docker logs trl-tunnel` 和 `docker compose logs web`。复核连接器与 `web` 同网、端口为 8000、Host 与域名一致、HTTPS 请求标头正确。 |
| 上传失败，返回 413 | 本项目单文件上限为 50 MiB。代理限制作用于整个请求，Free 和 Pro 默认 100 MB。先逐个上传大文件，开发时改为分批提交。[上传限制](https://developers.cloudflare.com/support/troubleshooting/http-status-codes/4xx-client-error/error-413/) |
| 出具等待后出现 524 | 先重新查看申请状态与已出具版本，确认是否已成功。当前 LibreOffice 最长等待 180 秒，超过代理默认的 125 秒读取超时。改为后台出具并查询结果，避免重复提交。[连接限制](https://developers.cloudflare.com/fundamentals/reference/connection-limits/) |
| 三种身份与邮件 | 走完一单，从另一企业打开材料链接应被拒绝。两位专家互不可见。邮件链接使用外部 HTTPS 域名。内外网各测一次上传、预览和下载。 |
| 切回直连 | 确认主机具备 80、443 入站条件。停止 `trl-tunnel`，撤下对应公开路由并清理冲突的隧道 DNS 记录，恢复原 DNS、`TRL_DOMAIN` 和 `gateway`，再执行 `docker compose up -d`。若无入站权限，保留原库并恢复上一个可用的连接器和路由。 |

## 托管替代

如果没有常开主机，隧道无法维持服务。采用 **Worker 入口、Cloudflare Containers 运行 Django、托管 PostgreSQL、私有 R2** 的组合。此路线需要开发和付费资源，部署前按[容器计费](https://developers.cloudflare.com/containers/platform/pricing/)核算运行时长、规格和流量，另计数据库、存储和备份费用。

参考《零运维边缘全栈方案 Cloudflare + Resend 落地手册》第 2、4、6 节，保留边缘入口、私有对象存储和定时调度。企业账号继续使用密码及机构审核，专家实名，发信仍使用单位邮箱。沿用图形验证码，Turnstile 可在后续单独验证。

| 开发顺序 | 具体改动 | 转入下一步的条件 |
| --- | --- | --- |
| 1. 保留应用和数据库行为 | 用 [Containers](https://developers.cloudflare.com/containers/get-started/) 启动现有 Django 镜像，Worker 转发请求。把 [生产配置](../config/production.py) 中的 `db` 改为可配置的托管 PostgreSQL 连接，启用 TLS。迁移和规则导入作为单独发布步骤。 | 空库只含正式规则。事务、行锁和并发批准测试通过。Workers 上 Django 的 D1 后端[缺少事务支持](https://developers.cloudflare.com/workers/languages/python/packages/django/#choose-a-database-setup)，直接替换会影响报告版本分配。 |
| 2. 文件移出容器 | [容器磁盘为临时存储](https://developers.cloudflare.com/containers/faq/)。通过 Django Storage 将佐证、企业材料、印章和报告写到私有 R2。[印章读取](../apps/reports/docx_render.py)改用文件流，转换时才写临时目录。 | 容器休眠、重启后授权下载摘要一致。优先经 Django 鉴权下载，必要时再为单个对象签发[短时链接](https://developers.cloudflare.com/r2/api/s3/presigned-urls/)。 |
| 3. 通知和出具后台化 | [Cron Triggers](https://developers.cloudflare.com/workers/configuration/cron-triggers/) 触发内部任务，复用 `run_notifications --once` 的投递和期限逻辑，避免与常驻 worker 重复运行。核对单位 SMTP 的出口要求，必要时使用单位中继。 | 开通、重置和任务邮件实收。Word 先归档，PDF 异步补生成，保持同版。重复执行任务只生成一个版本。 |
| 4. 切换与撤回 | 用虚构项目验证，再暂停旧库写入，备份、迁移、对账，最后切入口。保留原环境。 | 项目数、用户权限、报告版本、附件 SHA-256 和三角色办理一致。新环境已有写入时先同步增量，保证仅一个环境可写。 |

## 新分支先交付什么

`codex/trl-cloudflare` 的第一批实现聚焦固定隧道。提供可选的 Compose 入口和独立试用配置，默认直连模式保持不变。令牌从只读文件加载，隧道模式不发布主机端口。用本地代理模拟 Host、HTTPS 与缓存行为，按角色复测登录、上传、下载和重置链接。

第二批处理多文件分批上传和报告后台出具，验收覆盖超时后的状态查询与重复批准。只有确定要脱离常开主机时，再投入托管替代。两条路线都保留现有 TRL 流程和 MRL 正式细则导入后自动开放的规则。
