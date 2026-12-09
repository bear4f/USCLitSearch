# LitSearch 前端交接说明（给 Gemini / 其他设计工具）

把这份文件和 `static/index.html`（当前实现）一起发给 Gemini，再把文末「可直接粘贴的提示词」贴进去即可。

---

## 1. 这是什么

一个给小范围同学用的文献检索页面：
- 后端（FastAPI，`app.py`）同时检索 OpenAlex / Crossref / PubMed / Europe PMC / arXiv / Semantic Scholar，合并去重后返回。
- 开放获取（OA）的 PDF 由服务器直接下载。
- 付费全文：生成「学校智能资源网关」链接（`https://yglib.usc.edu.cn/go?url=…`），**由用户在自己的浏览器里用自己的校园账号登录**，服务器不碰账号。

前端只有一个文件：`static/index.html`，由后端在 `/` 直接返回。**不要引入构建步骤**（不用 npm / React / Vite），原生 HTML + CSS + JS 即可。

## 2. 硬性约束

1. **单文件**：所有 CSS、JS 写在 `index.html` 里。
2. **不能依赖境外 CDN**：Google Fonts、jsDelivr、unpkg 等在校园网里经常打不开。字体只用系统字体栈（宋体 / 苹方 / 雅黑 / Georgia 等）。
3. **接口不能改**：只能调用下面第 3 节列出的接口，字段名照用。
4. **外链必须新标签打开，并带 `rel="noopener noreferrer"`**（网关对来源页敏感）。
5. **网关链接原样使用**，不要对 `url` 再做 `encodeURIComponent`；后端已经拼好了。
6. 所有插入页面的文本都要做 HTML 转义（标题、摘要里可能有 `<`、`&`）。
7. 支持浅色 / 深色模式（`prefers-color-scheme`），支持手机宽度（≥ 360px）。

## 3. 后端接口

所有接口都是 GET，返回 JSON（下载接口除外）。

### 3.1 `/api/search?q=<检索词>&sources=<逗号分隔>&n=<每源条数，默认 15>`

`sources` 可选值：`openalex, crossref, pubmed, europepmc, arxiv, s2`

```json
{
  "status": { "openalex": 15, "crossref": 15, "europepmc": "超时", "s2": "error: HTTP 429" },
  "results": [
    {
      "title": "Satisfaction in Patients After Rhinoplasty ...",
      "authors": ["Nasir Khan", "Mamoon Rashid", "..."],
      "year": 2019,
      "venue": "Cureus",
      "doi": "10.7759/cureus.5283",        // 可能为 null
      "pmid": "31538023",                   // 可能为 null
      "pmcid": null,
      "arxiv": null,
      "abstract": "",                        // 可能为空字符串
      "cited_by": 16,                        // 可能为 null
      "oa_pdfs": ["https://..."],            // 检索阶段已知的开放 PDF，可能为空
      "landing": "https://doi.org/10.7759/cureus.5283",
      "sources": ["Crossref", "PubMed"]
    }
  ]
}
```
- `status` 的值：数字 = 该源返回条数；字符串 = 失败原因（含「超时」或 `error: …`）。
- 检索通常 5–15 秒，需要加载态。

### 3.2 `/api/gateway-links?q=<检索词>`

关键词级：用同一个检索词在学校订购的平台里搜。

```json
[
  { "id": "cnki", "name": "中国知网 CNKI", "note": "中文全文下载；也收录部分外文题录",
    "searchable": true,  "url": "https://yglib.usc.edu.cn/go?url=https://kns.cnki.net/kns8s/defaultresult/index?kw=..." },
  { "id": "pubmed_local", "name": "本地PubMed检索", "note": "医学外文，打开后粘贴标题/PMID 检索",
    "searchable": false, "url": "https://yglib.usc.edu.cn/go?url=https://www.tsgyun.com" }
]
```
- `searchable: false`：平台不支持带参数检索，只能打开首页。**点击时要同时把检索词复制到剪贴板**，并提示「已复制，进入平台后粘贴」。

### 3.3 `/api/school-links?title=<标题>&doi=<DOI，可选>`

单篇级：按这篇文章在学校平台里定位（中文标题优先知网，外文优先超星 / EBSCO / 医学库）。

```json
{ "lang": "en", "copy_text": "10.1093/asjof/ojag043", "links": [ /* 结构同 3.2 */ ] }
```
- `copy_text`：有 DOI 时是 DOI，否则是标题；不可检索的平台点击时复制它。
- 特例：`id == "pubmed_local"` 且文章有 `pmid` 时，复制 PMID 更好用。

### 3.4 `/api/fulltext?doi=<DOI>`

```json
{
  "doi": "10.1093/asjof/ojag043",
  "oa": [ { "url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC.../pdf/", "via": "OpenAlex (PubMed Central)" } ],
  "publisher_url": "https://academic.oup.com/...",
  "gateway_url": "https://yglib.usc.edu.cn/go?url=https://academic.oup.com/...",
  "institution_login": { "name": "ScienceDirect 机构登录", "url": "https://..." },   // 可能为 null
  "cached": false                                                                    // 服务器是否已缓存 PDF
}
```
- 需要 3–10 秒。

### 3.5 `/api/download?doi=<DOI>`

- 成功：返回 `application/pdf` 文件流（带 `Content-Disposition` 文件名）。
- 失败：HTTP 404，`{"detail": {"msg": "服务器无法直接取回 PDF……", "tried": ["OpenAlex (PubMed Central): HTTP 200, 非 PDF", "..."]}}`。PMC / Europe PMC 经常被反爬挡住，这是常态，要把 `msg` 和 `tried` 友好地展示出来，并引导用户点 OA 链接在浏览器里打开。
- 建议用 `fetch` + Blob 触发下载，失败时就地显示错误，而不是跳到一个 JSON 页面。

### 3.6 `/api/config`

```json
{ "unpaywall": false, "gateway_base": "https://yglib.usc.edu.cn", "s2_key": false }
```
可选：用来提示「未配置 Unpaywall 邮箱 / S2 Key，结果可能偏少」。

## 4. 必须保留的功能

| 功能 | 说明 |
|---|---|
| 检索框 | 关键词 / 标题 / DOI；`/` 键聚焦；支持 `?q=` 打开即检索 |
| 数据源开关 | 默认不勾选 arXiv 和 Europe PMC，记住上次选择（localStorage） |
| 学校平台快捷入口 | 检索后显示 3.2 的链接（不可检索的点击即复制检索词） |
| 结果列表 | 标题（链接到 `landing`）、作者（超过 6 位显示「等 N 人」）、期刊、年份、被引、DOI、PMID、来源、是否有开放全文、摘要（默认折叠，可展开） |
| 排序筛选 | 综合 / 最新 / 被引最多、年份区间交给后端重新检索；只看开放全文、只看有摘要在前端筛选 |
| 勾选导出 | 勾选多篇 → 导出 RIS / BibTeX、打包下载开放全文 |
| 相关文献 | 抽屉里：被引用 / 参考文献 / 相似文献（`/api/related`） |
| 各源状态 | 每个源返回条数，失败显示「超时 / 出错」 |
| 单篇「获取全文」 | 调 3.3 + 3.4，分三块：① 开放全文（下载按钮 + 各来源链接）② 学校数据库（经网关）③ 出版商原文（经网关打开 + CARSI 机构登录） |
| 引用 | 生成 GB/T 7714 期刊格式并复制 |
| 加载、空结果、出错状态 | 都要有 |

## 5. 当前设计方向（可推翻）

- 调性：图书馆 / 学术期刊排版，而不是 SaaS 仪表盘。暖白纸色背景、墨黑文字、深红强调色、细线分隔代替卡片阴影、标题用衬线字体、DOI 用等宽字体。
- 布局：首页大标题 + 大检索框；检索后收成吸顶条；左侧筛选栏，右侧编号结果列表；单篇全文用右侧抽屉。
- 想避免的「AI 味」：蓝紫渐变、大圆角卡片堆叠、到处是 emoji、玻璃拟态、每个元素都有阴影。

---

## 可直接粘贴的提示词

> 我有一个本地文献检索网站，前端是单个 `index.html`（附件），后端接口说明见附件 `FRONTEND_HANDOFF.md`。请重新设计并完整重写这个 `index.html`：
>
> 1. 严格遵守说明里「硬性约束」和「后端接口」两节：单文件、原生 JS、不用任何境外 CDN 和网络字体、接口和字段名不改、外链 `target="_blank" rel="noopener noreferrer"`、网关链接原样使用。
> 2. 「必须保留的功能」表里的每一项都要实现。
> 3. 视觉上要像一份精心排版的学术出版物或图书馆检索系统，有明确的设计个性，不要通用 SaaS / AI 模板感（避免蓝紫渐变、大圆角卡片、emoji、玻璃拟态）。可以参考「当前设计方向」，也可以提出更好的方案。
> 4. 同时适配桌面和手机，支持深色模式。
> 5. 直接输出完整的 `index.html` 代码，不要省略任何部分。

## 补充：检索模式字段（新版后端）

`/api/search` 的返回值新增以下字段，界面需要展示：

| 字段 | 说明 |
|---|---|
| `mode` | `keyword` 普通 / `doi` DOI 精确查找 / `multi` 多关键词同时命中 / `doi+keyword` |
| `dois` | 识别出的 DOI 列表（DOI 模式下结果按此顺序排列） |
| `missing_dois` | 各库都查不到的 DOI，需醒目提示 |
| `terms` | 多关键词模式下拆出的关键词 |
| `results[].hits` | 该条命中了几个关键词，显示为「命中 x/N」，并提供「只看全部关键词命中」筛选 |
| `results[].kind` | `article` 或 `trial`（临床试验） |
| `results[].trial` | 临床试验信息：`nct, status, type, phase, conditions, enrollment, has_results` |

数据源新增 `doaj`、`core`（`/api/config` 的 `core_key` 为 false 时禁用该开关）、`ctgov`（临床试验）。

## 排序、年份、翻页、中文（新版后端）

`/api/search` 和 `/api/search/stream` 新增参数：

| 参数 | 说明 |
|---|---|
| `sort` | `rel`（默认，综合）/ `year`（最新）/ `cited`（被引最多）；由各数据源排序，后端再合并 |
| `y1`、`y2` | 年份区间（1800–2100），交给各数据源筛选；DOI 精确查找不受限制 |
| `page` | 第几页（1–20），每个数据源取 `n` 条的下一页 |
| `xl` | 默认 `true`：中文检索词按词表译成英文一起检索；`false` 只用中文原词 |

返回新增：`sort, y1, y2, page, n`；`more`（还有下一页）；`translated`（`{terms, pairs:[[中文,英文]], untranslated}`，没有中文或没译出来时为 `null`）；`results[].score`（综合排序得分）。

## 相关文献 `/api/related?doi=<DOI>`

数据来自 OpenAlex，缓存 1 小时：

```json
{"found": true, "cited_by_count": 25, "references_count": 26,
 "cited_by": [...], "references": [...], "related": [...]}
```

三个列表里的条目字段同 `results[]`（`cited_by` 取被引最多的 25 篇，`references` 最多 50 篇，`related` 最多 20 篇）。OpenAlex 没有这篇时返回 `{"found": false}`。

## 前端功能（新版）

- 勾选、导出 RIS / BibTeX、打包下载开放全文（浏览器逐篇调 `/api/download`，在本地合成 zip，最多 50 篇）都在前端完成，后端无需新接口。
- 已选文献存在 `localStorage`（`ls.sel`），跨检索保留。

## 流式检索 `/api/search/stream`

参数与 `/api/search` 相同，返回 `text/event-stream`。每个数据源完成后推一条 `data: {…}`，内容是**合并后的完整结果快照**（不是增量），字段同 `/api/search`，另有：

- `partial`：`true` 表示还有数据源在检索；最后一条为 `false`
- `pending`：还在检索的数据源列表
- `status[源]`：`"检索中"` / 结果条数 / `"超时"` / `"失败: …"`
- `cached`：`true` 表示来自服务器缓存（只推一条）

前端每收到一条就整体重绘即可；新检索时用 `AbortController` 中止上一次。`missing_dois` 只在最后一条里有意义。
