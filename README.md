# USCLitSearch · 文献聚合检索

给小范围同学自用的文献检索平台：一次检索多个学术库，开放全文直接下载，付费全文经**南华大学智能资源网关**、用**每个人自己的校园账号**打开。

- **检索来源**：OpenAlex、Crossref、PubMed、Europe PMC、DOAJ、CORE、ClinicalTrials.gov（临床试验）、arXiv、Semantic Scholar，合并去重。Europe PMC 和 arXiv 默认不勾选（前者常常很慢）。
- **排序、年份、翻页**：交给各数据源去做（「最新发表」「被引最多」和年份区间会重新检索），「加载更多」取各源的下一页。「综合」排序按标题/摘要命中、多源收录、各源自身排名、年均被引和新近程度打分。
- **中文检索**：内置医学中英词表 [`glossary_zh_en.tsv`](glossary_zh_en.tsv)，中文检索词自动译成英文一起检索（OpenAlex、Crossref 同时用中文原词），不调用任何外部翻译服务。
- **导出与批量下载**：勾选多篇（可跨多次检索攒一批），一键导出 RIS（EndNote / Zotero / NoteExpress）或 BibTeX；有开放全文的打包成一个 zip，下载不到的列在压缩包里的清单中。
- **相关文献**：「获取全文」抽屉里列出被引用、参考文献、相似文献（OpenAlex 数据），点标题即可检索那一篇。
- **开放全文**：Unpaywall、OpenAlex、Europe PMC、DOAJ、CORE 汇总开放 PDF，服务器下载、校验并缓存。
- **学校数据库**：生成 `yglib.usc.edu.cn/go?url=…` 网关链接，直达知网、超星发现、EBSCO、本地 PubMed、中科医库、纬度文献互助等，在你自己的浏览器里登录。
- **引用**：一键复制 GB/T 7714 格式。

### 检索写法

| 输入 | 方式 |
|---|---|
| `10.1093/asjof/ojag043` | **DOI 精确查找**：只返回这一篇（可带 `https://doi.org/`、`doi:` 前缀） |
| `10.1093/asjof/ojag043 10.7759/cureus.5283` | 多个 DOI 一起查，按输入顺序列出；查不到的会单独提示 |
| `rhinoplasty; anxiety; depression` | **多关键词同时命中**：用 `;` `，` `、` `\|` 或 `AND` 分隔，命中越多越靠前，可勾选「只看全部关键词命中」 |
| `rhinoplasty patient satisfaction` | 普通关键词检索 |
| `鼻整形术后焦虑` | **中文**：按词表译成 `rhinoplasty postoperative anxiety` 一起检索，界面上显示对照，可切换「只查中文原词」 |

词表是纯文本，一行一条 `中文<Tab>英文`，`#` 开头为注释；缺词时直接往里加，`litsearch update` 后生效。

> 服务器**不保存、不代用**任何人的网关账号密码；网关登录只发生在每个使用者自己的浏览器里。请遵守学校电子资源使用规定，不要批量下载。

---

## 一键部署到 VPS（Docker）

需要一台 Linux VPS（Debian / Ubuntu / CentOS 均可，1 核 1 G 足够），用 root 执行：

```bash
curl -fsSL https://raw.githubusercontent.com/bear4f/USCLitSearch/main/install.sh | sudo bash
```

脚本会自动：安装 Docker → 下载代码到 `/opt/usclitsearch` → **引导你配置域名和 HTTPS 证书** → 构建并启动 → 安装 `litsearch` 运维命令。结束时会打印访问地址。默认不设访问密码，打开网址即可使用。

再次运行同一条命令等于更新到最新版，不会覆盖已有配置。

**国内 VPS** 访问 GitHub / Docker 较慢时：

```bash
git clone https://github.com/bear4f/USCLitSearch.git /opt/usclitsearch
cd /opt/usclitsearch && DOCKER_MIRROR=Aliyun bash install.sh
```

再用 `litsearch config` 设置 `PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple`、`GOPROXY=https://goproxy.cn,direct` 加速构建。

### 域名反代与 HTTPS 证书

安装向导只问两项：**域名** 和 **申请证书的邮箱**。之后 Caddy 自动向 Let's Encrypt 申请证书，有效期 90 天，**到期前约 30 天自动续期**。

Cloudflare 上（橙色云朵、灰色云朵都可以）：

- A 记录指向 VPS 的 IP；
- SSL/TLS 加密模式选 **完全（严格）Full (strict)**，不要选「灵活」；
- 边缘证书里的「始终使用 HTTPS」保持关闭：证书续期要走 80 端口，HTTP 跳转 HTTPS 由本机自动完成；
- VPS 防火墙放行 TCP **80、443**。

**80/443 被别的程序占用时**（例如 VPS 上已有 Nginx、宝塔、其他 Docker 项目），安装和更新会显示是谁占用的，并自动换到 Cloudflare 支持的高位端口（HTTP 8080、HTTPS 8443 等），**不需要 API 令牌**。这时访客看到的是 Cloudflare 的证书（自动续期），本机先尝试 Let's Encrypt，拿不到就用自签证书。Cloudflare 上这样设：

- DNS 保持橙色云朵；
- SSL/TLS 加密模式改为 **完全 Full**（不选「严格」）；
- 规则 → Origin Rules → 主机名等于你的域名 → 目标端口改写为 8443；
- 打开「始终使用 HTTPS」。

之后直接访问 `https://你的域名`。不加 Origin Rule 时访问 `https://你的域名:8443`。

手动换端口：`litsearch port 2053 2052`（HTTPS、HTTP）；`litsearch port` 不带参数 = 优先用回 80/443，被占用再自动换。

以后换域名：`litsearch domain`；看证书有效期：`litsearch cert`；申请失败看 `litsearch logs caddy`。

无人值守安装（不弹问题）：

```bash
curl -fsSL https://raw.githubusercontent.com/bear4f/USCLitSearch/main/install.sh | sudo NONINTERACTIVE=1 \
  DOMAIN=lit.example.com ACME_EMAIL=you@example.com bash
```

## 日常维护

| 命令 | 作用 |
|---|---|
| `litsearch update` | 拉取 GitHub 最新代码并重建，**更新只需要这一条** |
| `litsearch status` | 运行状态、当前版本、PDF 缓存大小 |
| `litsearch info` | 显示访问地址（和密码，如已开启） |
| `litsearch domain` | 设置 / 修改域名和 HTTPS 证书（向导） |
| `litsearch cert` | 查看证书有效期 |
| `litsearch port [HTTPS] [HTTP]` | 更换反代端口；不带参数自动选空闲端口 |
| `litsearch logs [caddy]` | 实时日志（加 `caddy` 看反代和证书） |
| `litsearch config` | 编辑配置（API Key、端口、域名等），保存后自动生效 |
| `litsearch passwd [新密码\|off]` | 开启 / 重置访问密码；`off` 关闭 |
| `litsearch backup` | 备份配置、证书和 PDF 缓存到 `~/` |
| `litsearch clean-cache` | 清空 PDF 缓存 |
| `litsearch restart` / `stop` / `start` | 重启 / 停止 / 启动 |
| `litsearch uninstall` | 删除容器（保留代码和数据） |

更新时新版本增加的配置项会自动补进 `.env`，原有的值不会被覆盖。

## 配置项（`.env`）

| 变量 | 说明 |
|---|---|
| `APP_USER` / `APP_PASSWORD` | 访问账号密码（HTTP Basic）。默认留空 = 打开即用；`litsearch passwd` 开启，`litsearch passwd off` 关闭 |
| `PORT` | 对外端口，默认 8000 |
| `HTTPS_MODE` | `off` / `http`（默认）/ `cloudflare`（可选：用 `CF_API_TOKEN` 做 DNS 验证） |
| `DOMAIN` | 绑定的域名 |
| `HTTP_PORT` / `HTTPS_PORT` | 反代对外端口，默认 80 / 443，被占用时自动更换 |
| `ACME_EMAIL` | 申请 Let's Encrypt 证书的邮箱 |
| `CF_API_TOKEN` | Cloudflare API Token（`HTTPS_MODE=cloudflare` 时需要） |
| `CORE_API_KEY` | [CORE](https://core.ac.uk/services/api) 免费申请；不填则 CORE 不可用 |
| `S2_API_KEY` | [Semantic Scholar](https://www.semanticscholar.org/product/api) Key；不填时该数据源不可用（公共额度几乎总被限流） |
| `NCBI_API_KEY` | [NCBI](https://account.ncbi.nlm.nih.gov/settings/) Key，可选；不填时 PubMed 每秒最多 3 次请求，服务器会自动排队 |
| `CONTACT_EMAIL` | 你的邮箱，启用 Unpaywall 并进入 OpenAlex / Crossref 优先队列 |
| `OPENALEX_API_KEY` | 可选 |
| `GATEWAY_BASE` | 学校网关地址，默认 `https://yglib.usc.edu.cn` |
| `DOWNLOAD_TIMEOUT` | 下载 PDF 时每个来源的最长等待秒数，默认 60 |
| `SOURCE_TIMEOUT` | 单个数据源最长等待秒数，默认 12（结果是逐个数据源推送的，慢的数据源不会拖住已返回的结果；最近失败过的数据源只等 6 秒） |
| `SEARCH_CACHE_TTL` | 同一检索的结果缓存秒数，默认 900；有数据源出错时只缓存 90 秒 |
| `PIP_INDEX_URL` / `GOPROXY` | 构建镜像时的 pip / Go 源（国内 VPS 可换镜像） |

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
