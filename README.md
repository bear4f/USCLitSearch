# USCLitSearch · 文献聚合检索

给小范围同学自用的文献检索平台：一次检索多个学术库，开放全文直接下载，付费全文经**南华大学智能资源网关**、用**每个人自己的校园账号**打开。

- **检索来源**：OpenAlex、Crossref、PubMed、Europe PMC、DOAJ、CORE、ClinicalTrials.gov（临床试验）、arXiv、Semantic Scholar，合并去重。
- **开放全文**：Unpaywall、OpenAlex、Europe PMC、DOAJ、CORE 汇总开放 PDF，服务器下载、校验并缓存。
- **学校数据库**：生成 `yglib.usc.edu.cn/go?url=…` 网关链接，直达知网、超星发现、EBSCO、本地 PubMed、中科医库、纬度文献互助等，在你自己的浏览器里登录。
- **引用**：一键复制 GB/T 7714 格式。

> 服务器**不保存、不代用**任何人的网关账号密码；网关登录只发生在每个使用者自己的浏览器里。请遵守学校电子资源使用规定，不要批量下载。

---

## 一键部署到 VPS（Docker）

需要一台 Linux VPS（Debian / Ubuntu / CentOS 均可，1 核 1 G 足够），用 root 执行：

```bash
curl -fsSL https://raw.githubusercontent.com/bear4f/USCLitSearch/main/install.sh | sudo bash
```

脚本会自动：安装 Docker → 下载代码到 `/opt/usclitsearch` → 生成随机访问密码 → 构建并启动 → 安装 `litsearch` 运维命令。结束时会打印访问地址、用户名和密码。

**国内 VPS** 访问 GitHub / Docker 较慢时：

```bash
git clone https://github.com/bear4f/USCLitSearch.git /opt/usclitsearch
cd /opt/usclitsearch && DOCKER_MIRROR=Aliyun bash install.sh
```

再在 `.env` 里设置 `PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple` 加速构建（`litsearch config`）。

### HTTPS（可选）

把域名解析到 VPS，安装时填入域名即可（或之后 `litsearch config` 里设置 `DOMAIN=你的域名`、`BIND_ADDR=127.0.0.1`），会自动用 Caddy 申请 Let's Encrypt 证书。需要放行 80 / 443 端口。

## 日常维护

| 命令 | 作用 |
|---|---|
| `litsearch update` | 拉取 GitHub 最新代码并重建，**更新只需要这一条** |
| `litsearch status` | 运行状态、当前版本、PDF 缓存大小 |
| `litsearch logs` | 实时日志 |
| `litsearch config` | 编辑配置（API Key、端口、域名等），保存后自动生效 |
| `litsearch passwd [新密码]` | 重置访问密码 |
| `litsearch backup` | 备份配置和 PDF 缓存到 `~/` |
| `litsearch clean-cache` | 清空 PDF 缓存 |
| `litsearch restart` / `stop` / `start` | 重启 / 停止 / 启动 |
| `litsearch uninstall` | 删除容器（保留代码和数据） |

重新运行 `install.sh` 也等于一次更新，不会覆盖已有的 `.env`。

## 配置项（`.env`）

| 变量 | 说明 |
|---|---|
| `APP_USER` / `APP_PASSWORD` | 访问账号密码（HTTP Basic）。**公网部署务必设置**，留空则任何人可用 |
| `PORT` | 对外端口，默认 8000 |
| `DOMAIN` | 域名，填了并用 `--profile https` 启动时自动 HTTPS |
| `CORE_API_KEY` | [CORE](https://core.ac.uk/services/api) 免费申请；不填则 CORE 不可用 |
| `S2_API_KEY` | [Semantic Scholar](https://www.semanticscholar.org/product/api) Key；不填时常被限流 |
| `CONTACT_EMAIL` | 你的邮箱，启用 Unpaywall 并进入 OpenAlex / Crossref 优先队列 |
| `OPENALEX_API_KEY` | 可选 |
| `GATEWAY_BASE` | 学校网关地址，默认 `https://yglib.usc.edu.cn` |
| `SOURCE_TIMEOUT` | 单个数据源最长等待秒数，默认 12 |
| `PIP_INDEX_URL` | 构建镜像时的 pip 源 |

## 本地开发

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app:app --reload --port 8000
```

- 后端：`app.py`（FastAPI，数据源函数 `src_*`，注册在 `SOURCES` 字典里）
- 前端：`static/index.html`（单文件，无构建步骤）
- 前端改版说明（可交给其他 AI / 设计师）：`FRONTEND_HANDOFF.md`
- 每次推送到 `main`，GitHub Actions 会构建镜像并自检（`.github/workflows/ci.yml`）

## 关于学校网关

- 入口格式为 `https://yglib.usc.edu.cn/go?url=<原始地址>`，未登录时网关会先跳统一身份认证。
- 网关只代理学校已订购并配置的数据库；出版商页面打开报 500，说明不在网关范围内，请改用知网 / 超星 / EBSCO 等平台。
- 平台列表在 `app.py` 的 `SCHOOL_PLATFORMS` 中维护。
