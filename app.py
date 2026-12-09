"""
LitSearch — 小范围文献聚合检索 + 合法全文获取

检索层：OpenAlex / Crossref / PubMed / Europe PMC / arXiv / Semantic Scholar /
        DOAJ / CORE / ClinicalTrials.gov（均为公开 API）
全文层：
  1. 开放获取（OA）PDF：服务器直接下载、校验、缓存
  2. 付费文献：生成「经学校资源网关访问」链接，由每位使用者在自己浏览器里用自己的账号打开
     —— 服务器不保存、不代用任何人的网关账号密码。

运行：.venv/bin/uvicorn app:app --port 8000
可选环境变量：
  CONTACT_EMAIL     你自己的邮箱，启用 Unpaywall 并进入 OpenAlex/Crossref 的 polite pool
  OPENALEX_API_KEY  OpenAlex API key（可选）
  S2_API_KEY        Semantic Scholar API key（可选，无 key 时经常被限流）
  CORE_API_KEY      CORE API key（https://core.ac.uk/services/api 免费申请；不设则不启用 CORE）
  GATEWAY_BASE      学校网关前缀，默认 https://yglib.usc.edu.cn
  APP_PASSWORD      访问密码（公网部署务必设置）；APP_USER 为用户名，默认 usc
"""
from __future__ import annotations

import asyncio
import base64
import html
from dataclasses import dataclass
import json
import math
import time
import os
import re
import secrets
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import quote, urlsplit, urljoin

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse

CONTACT_EMAIL = os.getenv("CONTACT_EMAIL", "").strip()
OPENALEX_API_KEY = os.getenv("OPENALEX_API_KEY", "").strip()
S2_API_KEY = os.getenv("S2_API_KEY", "").strip()
NCBI_API_KEY = os.getenv("NCBI_API_KEY", "").strip()   # 可选：PubMed 限速从每秒 3 次提高到 10 次
CORE_API_KEY = os.getenv("CORE_API_KEY", "").strip()
GATEWAY_BASE = os.getenv("GATEWAY_BASE", "https://yglib.usc.edu.cn").rstrip("/")

ROOT = Path(__file__).parent
DL_DIR = ROOT / "downloads"
DL_DIR.mkdir(exist_ok=True)

UA = "LitSearch/0.1 (personal academic search tool)" + (f"; mailto:{CONTACT_EMAIL}" if CONTACT_EMAIL else "")
TIMEOUT = httpx.Timeout(20.0, connect=10.0)
DL_TIMEOUT = httpx.Timeout(30.0, connect=8.0)   # 下载 PDF：单次读写超时
DL_EACH = float(os.getenv("DOWNLOAD_TIMEOUT", "60"))  # 每个来源的总时限（秒）
SOURCE_TIMEOUT = float(os.getenv("SOURCE_TIMEOUT", "12"))  # 单个来源最长等待秒数，超时则跳过

app = FastAPI(title="LitSearch")

# ---------------------------------------------------------------- 访问控制
# 部署到公网 VPS 时设置 APP_PASSWORD，浏览器会弹出登录框（用户名 APP_USER，默认 usc）。
APP_USER = os.getenv("APP_USER", "usc").strip() or "usc"
APP_PASSWORD = os.getenv("APP_PASSWORD", "").strip()


@app.middleware("http")
async def basic_auth(request: Request, call_next):
    if not APP_PASSWORD or request.url.path == "/healthz":
        return await call_next(request)
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("basic "):
        try:
            user, _, pwd = base64.b64decode(auth[6:]).decode("utf-8").partition(":")
            if secrets.compare_digest(user, APP_USER) and secrets.compare_digest(pwd, APP_PASSWORD):
                return await call_next(request)
        except Exception:
            pass
    return Response("需要登录", status_code=401, headers={"WWW-Authenticate": 'Basic realm="LitSearch", charset="UTF-8"'})


@app.get("/healthz")
async def healthz():
    return {"ok": True}


# ---------------------------------------------------------------- helpers
def norm_doi(doi: str | None) -> str | None:
    if not doi:
        return None
    doi = doi.strip().lower()
    doi = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:)", "", doi)
    return doi or None


def norm_title(t: str | None) -> str:
    return re.sub(r"[^0-9a-z一-鿿]", "", (t or "").lower())[:120]


def strip_tags(s: str | None) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", s or "")).replace("\r", "").strip()


def gateway_url(url: str) -> str:
    """把普通出版商 URL 改写为学校资源网关 URL：
    https://www.example.com/a/b -> {GATEWAY_BASE}/https/443/www.example.com/a/b
    格式依据网关帮助页（yglib.usc.edu.cn/http/80/ 与 /https/443/）。
    若实际格式不同（例如主机名被加密），只需改这一个函数。"""
    # 网关官方入口：/go?url=<原始地址>。未登录时会先跳统一登录，登录后由网关
    # 自行选择访问方式（如 YITLINK4）并转到代理地址；直接拼 /https/443/host 会 500。
    p = urlsplit(url)
    if not p.scheme or not p.netloc:
        return url
    # 与网关前端自身写法一致：原样拼接，不再二次编码（如 /go?url=https://ss.zhizhen.com/s?sw=...）
    return f"{GATEWAY_BASE}/go?url={url}"


def rec(**kw) -> dict:
    base = dict(title="", authors=[], year=None, venue="", doi=None, pmid=None, pmcid=None,
                arxiv=None, abstract="", cited_by=None, oa_pdfs=[], landing=None, sources=[],
                kind="article", trial=None)
    base.update(kw)
    return base


# ---------------------------------------------------------------- sources
@dataclass(frozen=True)
class Opt:
    """交给各数据源的检索条件：年份范围、排序、页码（从 1 开始）。"""
    y1: int | None = None
    y2: int | None = None
    sort: str = "rel"          # rel 综合 / year 最新发表 / cited 被引最多
    page: int = 1

    def off(self, n: int) -> int:
        return (self.page - 1) * n


NOOPT = Opt()


async def src_openalex(c: httpx.AsyncClient, q: str, n: int, o: Opt = NOOPT) -> list[dict]:
    p = {"per-page": n, "page": o.page}
    f = []
    if o.sort == "rel":
        p["search"] = q
    else:   # 按时间 / 被引排序时只在标题和摘要里找，避免全文里顺带提到的文献排到前面
        f.append(f"title_and_abstract.search:{q.replace(',', ' ')}")
    if o.y1:
        f.append(f"from_publication_date:{o.y1}-01-01")
    if o.y2:
        f.append(f"to_publication_date:{o.y2}-12-31")
    if f:
        p["filter"] = ",".join(f)
    if o.sort == "year":
        p["sort"] = "publication_date:desc"
    elif o.sort == "cited":
        p["sort"] = "cited_by_count:desc"
    return await _openalex(c, p)


async def _openalex(c: httpx.AsyncClient, params: dict) -> list[dict]:
    if CONTACT_EMAIL:
        params["mailto"] = CONTACT_EMAIL
    if OPENALEX_API_KEY:
        params["api_key"] = OPENALEX_API_KEY
    r = await c.get("https://api.openalex.org/works", params=params)
    r.raise_for_status()
    out = []
    for w in r.json().get("results", []):
        inv = w.get("abstract_inverted_index") or {}
        abstract = ""
        if inv:
            pos = sorted((i, word) for word, idx in inv.items() for i in idx)
            abstract = " ".join(word for _, word in pos)
        pdfs = []
        for loc in w.get("locations") or []:
            if loc.get("is_oa") and loc.get("pdf_url"):
                pdfs.append(loc["pdf_url"])
        loc = w.get("primary_location") or {}
        ids = w.get("ids") or {}
        pmid = (ids.get("pmid") or "").rsplit("/", 1)[-1] or None
        pmcid = (ids.get("pmcid") or "").rsplit("/", 1)[-1] or None
        out.append(rec(
            title=w.get("title") or "",
            authors=[a["author"]["display_name"] for a in (w.get("authorships") or [])[:8]],
            year=w.get("publication_year"),
            venue=((loc.get("source") or {}).get("display_name") or ""),
            doi=norm_doi(w.get("doi")), pmid=pmid, pmcid=pmcid,
            abstract=abstract, cited_by=w.get("cited_by_count"),
            oa_pdfs=pdfs, landing=loc.get("landing_page_url"), sources=["OpenAlex"],
        ))
    return out


async def src_crossref(c: httpx.AsyncClient, q: str, n: int, o: Opt = NOOPT) -> list[dict]:
    params = {"query": q, "rows": n, "offset": o.off(n),
              "select": "DOI,title,author,issued,container-title,abstract,is-referenced-by-count,URL"}
    f = ([f"from-pub-date:{o.y1}"] if o.y1 else []) + ([f"until-pub-date:{o.y2}-12-31"] if o.y2 else [])
    if f:
        params["filter"] = ",".join(f)
    # 不把排序交给 Crossref：它的 query 是「任一词命中」，按时间 / 被引排会全是无关记录。仍按相关度取，合并后再排
    if CONTACT_EMAIL:
        params["mailto"] = CONTACT_EMAIL
    r = await c.get("https://api.crossref.org/works", params=params)
    r.raise_for_status()
    out = [_crossref_item(it) for it in r.json()["message"]["items"]]
    if o.sort != "rel":
        # Crossref 的 query 是「任一词命中」，按时间 / 被引排序时会混进大量无关记录：要求标题或摘要含全部检索词
        ws = _stems([q])
        out = [x for x in out if all(w in f"{x['title']} {x['abstract']}".lower() for w in ws)]
    return out


def _crossref_item(it: dict) -> dict:
    parts = (it.get("issued") or {}).get("date-parts") or [[None]]
    if parts[0][0] and parts[0][0] > time.localtime().tm_year + 1:   # 元数据里偶有 2115 之类的错误年份
        parts = [[None]]
    return rec(
        title=(it.get("title") or [""])[0],
        authors=[f"{a.get('given', '')} {a.get('family', '')}".strip() for a in (it.get("author") or [])[:8]],
        year=parts[0][0], venue=(it.get("container-title") or [""])[0],
        doi=norm_doi(it.get("DOI")), abstract=strip_tags(it.get("abstract")),
        cited_by=it.get("is-referenced-by-count"), landing=it.get("URL"), sources=["Crossref"],
    )


_NCBI_LOCK = asyncio.Lock()
_NCBI_LAST = 0.0


async def ncbi_get(c: httpx.AsyncClient, url: str, params: dict) -> httpx.Response:
    """PubMed E-utilities 无 Key 时每秒最多 3 次：整个服务排队错开发送，遇到 429 等一下再试一次。"""
    global _NCBI_LAST
    params = {**params, "tool": "litsearch", **({"api_key": NCBI_API_KEY} if NCBI_API_KEY else {})}
    gap = 0.12 if NCBI_API_KEY else 0.4
    for attempt in range(3):
        async with _NCBI_LOCK:
            wait = _NCBI_LAST + gap - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            _NCBI_LAST = time.monotonic()
        r = await c.get(url, params=params)
        if r.status_code != 429 or attempt == 2:
            break
        _NCBI_LAST = time.monotonic() + 1.0   # 被限流：后面排队的请求也一起往后推
        await asyncio.sleep(1.2 * (attempt + 1))
    r.raise_for_status()
    return r


async def src_pubmed(c: httpx.AsyncClient, q: str, n: int, o: Opt = NOOPT) -> list[dict]:
    eu = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
    p = {"db": "pubmed", "term": q, "retmax": n, "retstart": o.off(n), "retmode": "json",
         "sort": "pub_date" if o.sort == "year" else "relevance"}   # PubMed 不支持按被引排序
    if o.y1 or o.y2:
        p.update(datetype="pdat", mindate=str(o.y1 or 1800), maxdate=str(o.y2 or 3000))
    r = await ncbi_get(c, f"{eu}/esearch.fcgi", p)
    ids = r.json()["esearchresult"]["idlist"]
    if not ids:
        return []
    r = await ncbi_get(c, f"{eu}/esummary.fcgi", {"db": "pubmed", "id": ",".join(ids), "retmode": "json"})
    res = r.json()["result"]
    out = []
    for pid in res.get("uids", []):
        d = res[pid]
        aid = {x["idtype"]: x["value"] for x in d.get("articleids", [])}
        year = (d.get("pubdate") or "")[:4]
        out.append(rec(
            title=d.get("title", ""), authors=[a["name"] for a in d.get("authors", [])[:8]],
            year=int(year) if year.isdigit() else None, venue=d.get("fulljournalname") or d.get("source", ""),
            doi=norm_doi(aid.get("doi")), pmid=pid, pmcid=aid.get("pmc"),
            landing=f"https://pubmed.ncbi.nlm.nih.gov/{pid}/", sources=["PubMed"],
        ))
    return out


async def src_europepmc(c: httpx.AsyncClient, q: str, n: int, o: Opt = NOOPT) -> list[dict]:
    if o.y1 or o.y2:
        q = f"({q}) AND PUB_YEAR:[{o.y1 or 1800} TO {o.y2 or 3000}]"
    p = {"query": q, "format": "json", "pageSize": min(n * o.page, 1000), "resultType": "core"}
    if o.sort in ("year", "cited"):
        p["sort"] = "P_PDATE_D desc" if o.sort == "year" else "CITED desc"
    r = await c.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search", params=p)
    r.raise_for_status()
    out = []
    for d in r.json().get("resultList", {}).get("result", [])[o.off(n):]:
        pdfs = [u["url"] for u in (d.get("fullTextUrlList") or {}).get("fullTextUrl", [])
                if u.get("documentStyle") == "pdf" and u.get("availabilityCode") in ("OA", "F")]
        pmcid = d.get("pmcid")
        if pmcid and d.get("isOpenAccess") == "Y":
            pdfs.append(f"https://europepmc.org/articles/{pmcid}?pdf=render")
        y = d.get("pubYear")
        out.append(rec(
            title=d.get("title", ""), authors=[s.strip() for s in (d.get("authorString") or "").split(",")[:8] if s.strip()],
            year=int(y) if y and y.isdigit() else None,
            venue=((d.get("journalInfo") or {}).get("journal") or {}).get("title", ""),
            doi=norm_doi(d.get("doi")), pmid=d.get("pmid"), pmcid=pmcid,
            abstract=strip_tags(d.get("abstractText")), cited_by=d.get("citedByCount"),
            oa_pdfs=pdfs, sources=["EuropePMC"],
        ))
    return out


async def src_arxiv(c: httpx.AsyncClient, q: str, n: int, o: Opt = NOOPT) -> list[dict]:
    sq = q if q.startswith("all:") or " AND all:" in q else f"all:{q}"
    if o.y1 or o.y2:
        sq = f"({sq}) AND submittedDate:[{o.y1 or 1990}01010000 TO {o.y2 or 2999}12312359]"
    p = {"search_query": sq, "max_results": n, "start": o.off(n)}
    if o.sort == "year":
        p.update(sortBy="submittedDate", sortOrder="descending")
    r = await c.get("https://export.arxiv.org/api/query", params=p)
    r.raise_for_status()
    ns = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
    out = []
    for e in ET.fromstring(r.text).findall("a:entry", ns):
        aid = (e.findtext("a:id", "", ns) or "").rsplit("/abs/", 1)[-1]
        doi = e.findtext("arxiv:doi", None, ns)
        pub = e.findtext("a:published", "", ns)
        out.append(rec(
            title=" ".join((e.findtext("a:title", "", ns) or "").split()),
            authors=[a.findtext("a:name", "", ns) for a in e.findall("a:author", ns)][:8],
            year=int(pub[:4]) if pub[:4].isdigit() else None, venue="arXiv",
            doi=norm_doi(doi), arxiv=aid, abstract=" ".join((e.findtext("a:summary", "", ns) or "").split()),
            oa_pdfs=[f"https://arxiv.org/pdf/{aid}"], landing=f"https://arxiv.org/abs/{aid}", sources=["arXiv"],
        ))
    return out


async def src_s2(c: httpx.AsyncClient, q: str, n: int, o: Opt = NOOPT) -> list[dict]:
    headers = {"x-api-key": S2_API_KEY} if S2_API_KEY else {}
    p = {"query": q, "limit": n, "offset": o.off(n), "fields": S2_FIELDS}
    if o.y1 or o.y2:
        p["year"] = f"{o.y1 or ''}-{o.y2 or ''}"
    r = await c.get("https://api.semanticscholar.org/graph/v1/paper/search", headers=headers, params=p)
    r.raise_for_status()
    return [_s2_paper(p) for p in r.json().get("data", [])]


S2_FIELDS = "title,authors,year,venue,externalIds,openAccessPdf,abstract,citationCount"


def _s2_paper(p: dict) -> dict:
    ex = p.get("externalIds") or {}
    pdf = (p.get("openAccessPdf") or {}).get("url")
    return rec(
        title=p.get("title") or "", authors=[a["name"] for a in (p.get("authors") or [])[:8]],
        year=p.get("year"), venue=p.get("venue") or "", doi=norm_doi(ex.get("DOI")),
        pmid=ex.get("PubMed"), pmcid=("PMC" + ex["PubMedCentral"]) if ex.get("PubMedCentral") else None,
        arxiv=ex.get("ArXiv"), abstract=p.get("abstract") or "", cited_by=p.get("citationCount"),
        oa_pdfs=[pdf] if pdf else [], sources=["SemanticScholar"],
    )


async def src_doaj(c: httpx.AsyncClient, q: str, n: int, o: Opt = NOOPT) -> list[dict]:
    """DOAJ：只收录开放获取期刊，结果都能免费阅读。"""
    d = norm_doi(q) if re.match(r"^\s*(https?://(dx\.)?doi\.org/|doi:)?10\.\d{4,}/", q, re.I) else None
    query = f'doi:"{d}"' if d else q
    if not d and (o.y1 or o.y2):
        query = f"({query}) AND bibjson.year:[{o.y1 or 1800} TO {o.y2 or time.localtime().tm_year + 1}]"
    p = {"pageSize": n, "page": o.page}
    if o.sort == "year":
        p["sort"] = "created_date:desc"   # DOAJ 不能按 bibjson.year 排序，用收录时间近似
    r = await c.get(f"https://doaj.org/api/search/articles/{quote(query, safe='')}", params=p)
    r.raise_for_status()
    out = []
    for it in r.json().get("results", []):
        b = it.get("bibjson") or {}
        doi = next((norm_doi(x.get("id")) for x in b.get("identifier") or [] if (x.get("type") or "").lower() == "doi"), None)
        links = [l for l in b.get("link") or [] if l.get("url")]
        pdfs = [l["url"] for l in links if (l.get("content_type") or "").upper() == "PDF"]
        page = next((l["url"] for l in links if (l.get("content_type") or "").upper() != "PDF"), None)
        y = str(b.get("year") or "")
        out.append(rec(
            title=b.get("title") or "", authors=[a.get("name", "") for a in (b.get("author") or [])[:8]],
            year=int(y) if y.isdigit() else None, venue=(b.get("journal") or {}).get("title", ""),
            doi=doi, abstract=strip_tags(b.get("abstract")), oa_pdfs=pdfs,
            landing=page or (f"https://doi.org/{doi}" if doi else None), sources=["DOAJ"],
        ))
    return out


def _core_headers() -> dict:
    if not CORE_API_KEY:
        raise RuntimeError("未设置 CORE_API_KEY")
    return {"Authorization": f"Bearer {CORE_API_KEY}"}


async def src_core(c: httpx.AsyncClient, q: str, n: int, o: Opt = NOOPT) -> list[dict]:
    """CORE：全球机构仓储里的开放全文（作者自存稿、学位论文等）。"""
    if o.y1:
        q = f"({q}) AND yearPublished>={o.y1}"
    if o.y2:
        q = f"({q}) AND yearPublished<={o.y2}"
    p = {"q": q, "limit": n, "offset": o.off(n)}
    if o.sort == "year":
        p["sort"] = "recency"
    r = await c.get("https://api.core.ac.uk/v3/search/works/", headers=_core_headers(), params=p)
    r.raise_for_status()
    out = []
    for w in r.json().get("results", []):
        pdfs = [u for u in [w.get("downloadUrl")] if u]
        page = next((l.get("url") for l in w.get("links") or [] if l.get("type") == "display"), None)
        journal = next((j.get("title") for j in w.get("journals") or [] if j.get("title")), "")
        out.append(rec(
            title=w.get("title") or "", authors=[a.get("name", "") for a in (w.get("authors") or [])[:8]],
            year=w.get("yearPublished"), venue=journal or w.get("publisher") or "",
            doi=norm_doi(w.get("doi")), abstract=(w.get("abstract") or "").strip(),
            cited_by=w.get("citationCount"), oa_pdfs=pdfs, landing=page, sources=["CORE"],
        ))
    return out


_CT_STATUS = {"RECRUITING": "招募中", "NOT_YET_RECRUITING": "尚未招募", "ACTIVE_NOT_RECRUITING": "进行中（不再招募）",
              "COMPLETED": "已完成", "TERMINATED": "已终止", "WITHDRAWN": "已撤回", "SUSPENDED": "已暂停",
              "ENROLLING_BY_INVITATION": "受邀入组", "UNKNOWN": "状态未知"}
_CT_TYPE = {"INTERVENTIONAL": "干预性研究", "OBSERVATIONAL": "观察性研究", "EXPANDED_ACCESS": "扩大使用"}


async def src_ctgov(c: httpx.AsyncClient, q: str, n: int, o: Opt = NOOPT) -> list[dict]:
    """ClinicalTrials.gov：临床试验注册记录（不是论文，没有 DOI）。"""
    p = {"query.term": q, "pageSize": min(n * o.page, 1000),
         "fields": "NCTId,BriefTitle,OfficialTitle,OverallStatus,StartDate,Phase,StudyType,"
                   "LeadSponsorName,BriefSummary,Condition,HasResults,EnrollmentCount"}
    if o.y1 or o.y2:
        p["filter.advanced"] = f"AREA[StartDate]RANGE[{o.y1 or 1900}-01-01,{o.y2 or 2999}-12-31]"
    if o.sort == "year":
        p["sort"] = "StartDate:desc"
    r = await c.get("https://clinicaltrials.gov/api/v2/studies", params=p)
    r.raise_for_status()
    out = []
    for st in r.json().get("studies", [])[o.off(n):]:
        p = st.get("protocolSection") or {}
        idm, sm = p.get("identificationModule") or {}, p.get("statusModule") or {}
        dm = p.get("designModule") or {}
        nct = idm.get("nctId")
        start = ((sm.get("startDateStruct") or {}).get("date") or "")[:4]
        phases = [x for x in dm.get("phases") or [] if x != "NA"]
        out.append(rec(
            title=idm.get("briefTitle") or idm.get("officialTitle") or nct or "",
            authors=[((p.get("sponsorCollaboratorsModule") or {}).get("leadSponsor") or {}).get("name", "")],
            year=int(start) if start.isdigit() else None, venue="ClinicalTrials.gov",
            abstract=((p.get("descriptionModule") or {}).get("briefSummary") or "").strip(),
            landing=f"https://clinicaltrials.gov/study/{nct}" if nct else None, sources=["ClinicalTrials.gov"],
            kind="trial", trial={
                "nct": nct, "status": _CT_STATUS.get(sm.get("overallStatus"), sm.get("overallStatus") or ""),
                "type": _CT_TYPE.get(dm.get("studyType"), dm.get("studyType") or ""),
                "phase": "/".join(x.replace("EARLY_PHASE", "早期 ").replace("PHASE", "") + "期" for x in phases),
                "conditions": (p.get("conditionsModule") or {}).get("conditions") or [],
                "enrollment": (dm.get("enrollmentInfo") or {}).get("count"),
                "has_results": bool(st.get("hasResults")),
            }))
    return out


SOURCES = {
    "openalex": src_openalex, "crossref": src_crossref, "pubmed": src_pubmed,
    "europepmc": src_europepmc, "arxiv": src_arxiv, "s2": src_s2,
    "doaj": src_doaj, "core": src_core, "ctgov": src_ctgov,
}



# ---------------------------------------------------------------- 查询解析
DOI_RE = re.compile(r"10\.\d{4,9}/[^\s\"<>，；、]+", re.I)
TERM_SPLIT = re.compile(r"\s*(?:[;；,，、|\n]+|\s+AND\s+|\s\+\s)\s*", re.I)


def parse_query(q: str) -> tuple[list[str], list[str]]:
    """拆出 DOI 和关键词组：
    - 文本里所有 DOI（可带 https://doi.org/ 或 doi: 前缀，可一次粘贴多个）
    - 其余部分按 ; ， 、 | 换行 AND 分成多个关键词组，要求同时命中"""
    q = re.sub(r"https?://(dx\.)?doi\.org/", " ", q, flags=re.I)
    q = re.sub(r"\bdoi:\s*", " ", q, flags=re.I)
    dois = [norm_doi(d.rstrip(".,;)]}")) for d in DOI_RE.findall(q)]
    rest = DOI_RE.sub(" ", q)
    terms = [t.strip() for t in TERM_SPLIT.split(rest) if t and t.strip()]
    return list(dict.fromkeys(d for d in dois if d)), terms


def and_query(src: str, terms: list[str]) -> str:
    """把多个关键词组翻译成各数据源的「同时包含」语法；不支持布尔的源退化为空格连接。"""
    if len(terms) == 1:
        return terms[0]
    if src == "arxiv":
        return " AND ".join(f'all:"{t}"' if " " in t else f"all:{t}" for t in terms)
    if src in ("pubmed", "europepmc", "openalex", "doaj", "core", "ctgov"):
        return " AND ".join(f"({t})" for t in terms)
    return " ".join(terms)


def term_hits(r: dict, terms: list[str]) -> int:
    """统计标题 + 摘要里命中了几个关键词组（一组里的每个词都要出现）。"""
    text = f"{r.get('title', '')} {r.get('abstract', '')}".lower()
    return sum(all(w in text for w in t.lower().split()) for t in terms)


async def doi_lookup(c: httpx.AsyncClient, src: str, dois: list[str]) -> list[dict]:
    """按 DOI 精确查找（不做模糊匹配）。不支持 DOI 查找的源返回空。"""
    if src == "openalex":
        return await _openalex(c, {"filter": "doi:" + "|".join(dois), "per-page": 50})
    if src == "crossref":
        async def one(d):
            r = await c.get(f"https://api.crossref.org/works/{quote(d, safe='/')}")
            return [_crossref_item(r.json()["message"])] if r.status_code == 200 else []
        return [x for part in await asyncio.gather(*map(one, dois)) for x in part]
    if src == "pubmed":
        return await src_pubmed(c, " OR ".join(f"{d}[doi]" for d in dois), len(dois) * 2)
    if src == "europepmc":
        return await src_europepmc(c, " OR ".join(f'DOI:"{d}"' for d in dois), len(dois) * 2)
    if src == "s2":
        headers = {"x-api-key": S2_API_KEY} if S2_API_KEY else {}
        r = await c.post("https://api.semanticscholar.org/graph/v1/paper/batch", params={"fields": S2_FIELDS},
                         json={"ids": [f"DOI:{d}" for d in dois]}, headers=headers)
        r.raise_for_status()
        return [_s2_paper(p) for p in r.json() if p]
    if src == "doaj":
        return [x for part in await asyncio.gather(*(src_doaj(c, d, 3) for d in dois)) for x in part]
    if src == "core":
        return await src_core(c, " OR ".join(f'doi:"{d}"' for d in dois), len(dois) * 2)
    return []


# ---------------------------------------------------------------- 中文检索词 → 英文
HAS_ZH = re.compile(r"[一-鿿]")
ZH_STOP = ("的", "与", "和", "及", "及其", "对", "在", "中", "之", "或", "等", "研究", "分析", "探讨", "影响",
           "关系", "应用", "效果", "观察", "进展", "现状", "相关", "基于", "方面", "情况", "作用", "因素")


def _load_glossary() -> dict[str, str]:
    g = {}
    f = ROOT / "glossary_zh_en.tsv"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip() and not line.startswith("#") and "\t" in line:
                zh, en = line.split("\t", 1)
                g[zh.strip().lower()] = en.strip()
    return g


GLOSSARY = _load_glossary()
_GL_MAX = max(map(len, GLOSSARY), default=1)


def _segment(t: str) -> list[tuple[str, str]]:
    """动态规划切词：让词表覆盖的字数最多（同样多时词数最少）。返回 [(片段, 类型)]，类型 g=词表 s=虚词 w=英文数字 x=不认识。"""
    n = len(t)
    best: list[tuple[int, int, list] | None] = [None] * (n + 1)
    best[0] = (0, 0, [])
    for i in range(n):
        if best[i] is None:
            continue
        cov, cnt, segs = best[i]
        cands = [(t[i:j], "g") for j in range(i + 1, min(n, i + _GL_MAX) + 1) if t[i:j] in GLOSSARY]
        cands += [(w, "s") for w in ZH_STOP if t.startswith(w, i)]
        if m := re.match(r"[0-9a-z\-+.']+", t[i:]):
            cands.append((m.group(), "w"))
        cands.append((t[i], "x"))
        for seg, kind in cands:
            j = i + len(seg)
            score = (cov + (len(seg) if kind in "gsw" else 0), -(cnt + 1))
            if best[j] is None or score > (best[j][0], -best[j][1]):
                best[j] = (score[0], cnt + 1, segs + [(seg, kind)])
    return best[n][2]


def zh_to_en(term: str) -> tuple[str, list[list[str]], list[str]]:
    """按词表把中文译成英文；返回（英文、对照、没译出来的部分）。英文、数字原样保留。"""
    out, pairs, miss = [], [], []
    for tok in term.split():
        pos, junk = 0, ""
        for seg, kind in _segment(tok.lower()):
            orig = tok[pos:pos + len(seg)]
            pos += len(seg)
            if kind == "x":
                junk += orig
                continue
            if junk:
                miss.append(junk); junk = ""
            if kind == "g":
                out.append(GLOSSARY[seg]); pairs.append([orig, GLOSSARY[seg]])
            elif kind == "w":
                out.append(orig)
        if junk:
            miss.append(junk)
    return " ".join(dict.fromkeys(out)), pairs, miss


def translate_terms(terms: list[str]) -> dict | None:
    if not any(HAS_ZH.search(t) for t in terms):
        return None
    en, pairs, miss = [], [], []
    for t in terms:
        e, p, m = zh_to_en(t)
        en.append(e); pairs += p; miss += m
    if not pairs:
        return None
    return {"terms": en, "pairs": pairs, "untranslated": list(dict.fromkeys(miss))}


# ---------------------------------------------------------------- 相关性打分
_STOPW = {"the", "and", "for", "with", "from", "into", "after", "before", "of", "in", "on", "to", "a", "an",
          "or", "by", "at", "as", "is", "are", "vs", "versus"}


def _stems(texts: list[str]) -> list[str]:
    ws = []
    for t in texts:
        for w in re.findall(r"[0-9a-z]+|[一-鿿]+", t.lower()):
            if w in _STOPW or (w.isascii() and len(w) < 3):
                continue
            ws.append(w[:max(5, int(len(w) * 0.75))] if w.isascii() and len(w) > 6 else w)
    return list(dict.fromkeys(ws))


def relevance(r: dict, words: list[str], phrases: list[str], now: int) -> float:
    """标题 / 摘要与检索词的匹配程度为主，兼顾多源命中、各源自身排名、年均被引和发表年份。"""
    title = (r.get("title") or "").lower()
    text = title + " " + (r.get("abstract") or "").lower()
    s = 0.0
    if words:
        s += 3.0 * sum(w in title for w in words) / len(words)
        s += 1.0 * sum(w in text for w in words) / len(words)
    if any(" " in p and p in title for p in phrases):
        s += 0.6
    s += 0.8 * math.log2(max(1, len(r.get("sources") or [])))
    s += 1.2 / (1 + r.get("_rank", 30) / 5)
    y = r.get("year")
    age = max(1, now - y + 1) if y else 10
    s += 0.3 * math.log1p((r.get("cited_by") or 0) / age)
    if y:
        s += 0.6 * max(0.0, 1 - (now - y) / 12)
    if r.get("oa_pdfs"):
        s += 0.15
    return round(s, 3)


def merge(results: list[dict]) -> list[dict]:
    """按 DOI（或标题）去重合并，保留信息最全的字段。"""
    merged: dict[str, dict] = {}
    for r in results:
        if r.get("kind") == "trial":
            merged["nct:" + str((r.get("trial") or {}).get("nct") or norm_title(r["title"]))] = r
            continue
        key = r["doi"] or ("t:" + norm_title(r["title"]))
        if key == "t:":
            continue
        # 无 DOI 的记录也尝试用标题匹配已有记录
        if not r["doi"]:
            tk = norm_title(r["title"])
            for k, m in merged.items():
                if m.get("kind") != "trial" and norm_title(m["title"]) == tk:
                    key = k
                    break
        if key not in merged:
            merged[key] = r
            continue
        m = merged[key]
        for f in ("title", "venue", "doi", "pmid", "pmcid", "arxiv", "landing", "year"):
            if not m.get(f) and r.get(f):
                m[f] = r[f]
        if len(r.get("abstract") or "") > len(m.get("abstract") or ""):
            m["abstract"] = r["abstract"]
        if len(r["authors"]) > len(m["authors"]):
            m["authors"] = r["authors"]
        m["cited_by"] = max(filter(None, [m.get("cited_by"), r.get("cited_by")]), default=None)
        m["_rank"] = min(m.get("_rank", 99), r.get("_rank", 99))
        m["oa_pdfs"] = list(dict.fromkeys(m["oa_pdfs"] + r["oa_pdfs"]))
        m["sources"] = list(dict.fromkeys(m["sources"] + r["sources"]))
    out = list(merged.values())
    # 被越多来源命中、越有全文、被引越多 → 越靠前
    out.sort(key=lambda m: (len(m["sources"]), bool(m["oa_pdfs"]), m.get("cited_by") or 0), reverse=True)
    return out


# ---------------------------------------------------------------- API
_C: httpx.AsyncClient | None = None


def client() -> httpx.AsyncClient:
    """全局复用的 HTTP 客户端：保持连接，省掉每次检索重新握手 TLS 的时间。"""
    global _C
    if _C is None or _C.is_closed:
        _C = httpx.AsyncClient(timeout=TIMEOUT, headers={"User-Agent": UA}, follow_redirects=True,
                               limits=httpx.Limits(max_connections=100, max_keepalive_connections=40, keepalive_expiry=90))
    return _C


@app.on_event("shutdown")
async def _close_client():
    if _C is not None:
        await _C.aclose()


SEARCH_TTL = int(os.getenv("SEARCH_CACHE_TTL", "900"))   # 同样的检索 15 分钟内直接用缓存
_SEARCH_CACHE: dict[tuple, tuple[float, dict]] = {}
_SRC_FAIL: dict[str, float] = {}   # 数据源最近一次失败 / 超时的时间


def _src_timeout(s: str) -> float:
    """最近 5 分钟内失败过的数据源只等 6 秒，避免每次都被它拖住。"""
    return min(SOURCE_TIMEOUT, 6.0) if time.time() - _SRC_FAIL.get(s, 0) < 300 else SOURCE_TIMEOUT


def _plan(q: str, sources: str, xl: bool = True):
    # CORE 必须有 Key；Semantic Scholar 无 Key 时公共额度几乎总是被用光（HTTP 429），直接跳过
    chosen = [s for s in sources.split(",") if s in SOURCES and (s != "core" or CORE_API_KEY) and (s != "s2" or S2_API_KEY)]
    dois, terms = parse_query(q)
    mode = "doi" if dois and not terms else ("multi" if len(terms) > 1 else "keyword")
    if dois and terms:
        mode = "doi+keyword"
    tr = translate_terms(terms) if xl else None
    return chosen, dois, terms, mode, tr


def _assemble(q, mode, dois, terms, tr, o: Opt, n, status, flat, pending=()) -> dict:
    if mode == "doi":
        # 只保留 DOI 完全一致的记录，按输入顺序排列
        flat = [r for r in flat if r["doi"] in dois]
    if (o.y1 or o.y2) and mode != "doi":   # 各源对「年份」的理解略有不同，统一再筛一次；输入的 DOI 不受年份限制
        flat = [r for r in flat if not r.get("year") or r.get("kind") == "trial" or r.get("doi") in dois
                or ((o.y1 or 0) <= r["year"] <= (o.y2 or 9999))]
    results = merge([dict(r) for r in flat])
    en = tr["terms"] if tr else []
    words = _stems(terms + en)
    now = time.localtime().tm_year
    for r in results:
        r["score"] = relevance(r, words, [t.lower() for t in terms + en], now)
        r.pop("_rank", None)
        if len(terms) > 1:  # 每组关键词：中文原词或英文译词命中其一即可
            r["hits"] = sum(term_hits(r, [t]) or (i < len(en) and bool(en[i]) and term_hits(r, [en[i]]))
                            for i, t in enumerate(terms))
    if o.sort == "year":
        results.sort(key=lambda r: (r.get("year") or 0, r["score"]), reverse=True)
    elif o.sort == "cited":
        results.sort(key=lambda r: (r.get("cited_by") or -1, r["score"]), reverse=True)
    else:
        results.sort(key=lambda r: (r.get("hits", 0), r["score"]), reverse=True)
    if dois:
        order = {d: i for i, d in enumerate(dois)}
        results.sort(key=lambda r: order.get(r["doi"], len(order)))   # 稳定排序：输入的 DOI 在最前
    found = {r["doi"] for r in results}
    return {"query": q, "mode": mode, "dois": dois, "terms": terms, "translated": tr,
            "missing_dois": [d for d in dois if d not in found] if not pending else [],
            "sort": o.sort, "y1": o.y1, "y2": o.y2, "page": o.page, "n": n,
            "more": mode != "doi" and any(isinstance(v, int) and v >= n for v in status.values()),
            "status": status, "pending": list(pending), "partial": bool(pending), "results": results}


ZH_SOURCES = ("openalex", "crossref")   # 这两个库收录中文文献，中文原词也查一遍


async def _search_iter(q: str, sources: str, n: int, o: Opt = NOOPT, xl: bool = True):
    """逐个数据源返回：每完成一个就产出一次合并后的结果快照，最后一次 partial=False。"""
    chosen, dois, terms, mode, tr = _plan(q, sources, xl)
    key = (q.strip(), tuple(sorted(chosen)), n, o, xl)
    if (hit := _SEARCH_CACHE.get(key)) and time.time() < hit[0]:
        yield {**hit[1], "cached": True}
        return
    c = client()
    en = [t for t in (tr["terms"] if tr else []) if t]

    async def run(s):
        out = []
        if dois and o.page == 1:
            out += await doi_lookup(c, s, dois)
        qs = []
        if en:
            qs.append(and_query(s, en))
            if s in ZH_SOURCES:
                qs.append(and_query(s, terms))
        elif terms:
            qs.append(and_query(s, terms))
        if s == "crossref":   # Crossref 公共接口限并发，依次查询
            parts = [await SOURCES[s](c, x, n, o) for x in qs]
        else:
            parts = await asyncio.gather(*(SOURCES[s](c, x, n, o) for x in qs))
        for part in parts:
            out += [{**r, "_rank": i} for i, r in enumerate(part)]
        return out

    async def named(s):
        try:
            return s, await asyncio.wait_for(run(s), _src_timeout(s))
        except Exception as e:
            return s, e

    status: dict = {s: "检索中" for s in chosen}
    flat: list[dict] = []
    pending = set(chosen)
    yield _assemble(q, mode, dois, terms, tr, o, n, dict(status), flat, pending)
    tasks = [asyncio.create_task(named(s)) for s in chosen]
    try:
        for fut in asyncio.as_completed(tasks):
            s, r = await fut
            pending.discard(s)
            if isinstance(r, Exception):
                _SRC_FAIL[s] = time.time()
                code = r.response.status_code if isinstance(r, httpx.HTTPStatusError) else None
                status[s] = ("超时" if isinstance(r, (asyncio.TimeoutError, TimeoutError))
                             else "限流（HTTP 429）" if code == 429
                             else f"失败: {f'HTTP {code}' if code else type(r).__name__} {'' if code else str(r)[:120]}".strip())
            else:
                _SRC_FAIL.pop(s, None)
                status[s] = len(r)
                flat.extend(r)
            snap = _assemble(q, mode, dois, terms, tr, o, n, dict(status), flat, sorted(pending))
            if not pending:
                # 全部成功缓存 15 分钟；有数据源出错只缓存 90 秒，稍后再试
                ok = all(isinstance(v, int) for v in status.values())
                _SEARCH_CACHE[key] = (time.time() + (SEARCH_TTL if ok else min(SEARCH_TTL, 90)), snap)
                while len(_SEARCH_CACHE) > 300:
                    _SEARCH_CACHE.pop(next(iter(_SEARCH_CACHE)))
            yield snap
    finally:
        for t in tasks:
            t.cancel()


SEARCH_HELP = """三种检索方式自动识别：
    1. 输入里有 DOI → 按 DOI 精确查找（可一次粘贴多个）
    2. 关键词用 ; ， 、 | 或 AND 分隔 → 多关键词「同时命中」
    3. 其他 → 普通关键词检索"""
DEFAULT_SOURCES = "openalex,crossref,pubmed,doaj,ctgov"   # Europe PMC 常常很慢，默认不查（与 PubMed 大量重叠）


def _opt(y1, y2, sort, page) -> Opt:
    if y1 and y2 and y1 > y2:
        y1, y2 = y2, y1
    return Opt(y1=y1, y2=y2, sort=sort if sort in ("rel", "year", "cited") else "rel", page=page)


SEARCH_ARGS = dict(
    y1=Query(None, ge=1800, le=2100, description="起始年"), y2=Query(None, ge=1800, le=2100, description="截止年"),
    sort=Query("rel", description="rel 综合 / year 最新发表 / cited 被引最多"),
    page=Query(1, ge=1, le=20, description="页码；每页每个数据源 n 条"),
    xl=Query(True, description="中文检索词是否同时译成英文检索"))


@app.get("/api/search", description=SEARCH_HELP)
async def search(q: str = Query(..., min_length=2), sources: str = DEFAULT_SOURCES,
                 n: int = Query(15, ge=1, le=50), y1: int | None = SEARCH_ARGS["y1"],
                 y2: int | None = SEARCH_ARGS["y2"], sort: str = SEARCH_ARGS["sort"],
                 page: int = SEARCH_ARGS["page"], xl: bool = SEARCH_ARGS["xl"]):
    last = None
    async for snap in _search_iter(q, sources, n, _opt(y1, y2, sort, page), xl):
        last = snap
    return last


@app.get("/api/search/stream", description="同 /api/search，但以 Server-Sent Events 逐个数据源推送结果快照。")
async def search_stream(q: str = Query(..., min_length=2), sources: str = DEFAULT_SOURCES,
                        n: int = Query(15, ge=1, le=50), y1: int | None = SEARCH_ARGS["y1"],
                        y2: int | None = SEARCH_ARGS["y2"], sort: str = SEARCH_ARGS["sort"],
                        page: int = SEARCH_ARGS["page"], xl: bool = SEARCH_ARGS["xl"]):
    o = _opt(y1, y2, sort, page)

    async def gen():
        async for snap in _search_iter(q, sources, n, o, xl):
            yield "data: " + json.dumps(snap, ensure_ascii=False) + "\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})


_REL_CACHE: dict[str, tuple[float, dict]] = {}
REL_SELECT = "id,doi,title,publication_year,primary_location,authorships,cited_by_count,ids,open_access"


@app.get("/api/related", description="相关文献（OpenAlex）：被哪些文献引用、参考文献、相似文献")
async def related(doi: str):
    doi = norm_doi(doi)
    if not doi:
        raise HTTPException(400, "需要 DOI")
    if (hit := _REL_CACHE.get(doi)) and time.time() - hit[0] < 3600:
        return hit[1]
    c = client()
    p = {"select": "id,referenced_works,related_works,cited_by_count,referenced_works_count"}
    if CONTACT_EMAIL:
        p["mailto"] = CONTACT_EMAIL
    if OPENALEX_API_KEY:
        p["api_key"] = OPENALEX_API_KEY
    r = await c.get(f"https://api.openalex.org/works/doi:{quote(doi, safe='/')}", params=p)
    if r.status_code == 404:
        return {"found": False}
    r.raise_for_status()
    w = r.json()
    wid = w["id"].rsplit("/", 1)[-1]

    async def by_ids(ids):
        ids = [i.rsplit("/", 1)[-1] for i in ids][:50]
        if not ids:
            return []
        return await _openalex(c, {"filter": "openalex_id:" + "|".join(ids), "per-page": 50, "select": REL_SELECT})

    async def safe(coro):
        try:
            return await asyncio.wait_for(coro, 12)
        except Exception:
            return []

    cited, refs, rel = await asyncio.gather(
        safe(_openalex(c, {"filter": f"cites:{wid}", "sort": "cited_by_count:desc", "per-page": 25, "select": REL_SELECT})),
        safe(by_ids(w.get("referenced_works") or [])),
        safe(by_ids((w.get("related_works") or [])[:20])))
    refs.sort(key=lambda x: x.get("cited_by") or 0, reverse=True)
    rel.sort(key=lambda x: x.get("cited_by") or 0, reverse=True)
    out = {"found": True, "cited_by_count": w.get("cited_by_count") or 0,
           "references_count": w.get("referenced_works_count") or len(refs),
           "cited_by": cited, "references": refs, "related": rel}
    _REL_CACHE[doi] = (time.time(), out)
    if len(_REL_CACHE) > 500:
        _REL_CACHE.pop(next(iter(_REL_CACHE)))
    return out


async def find_oa(c: httpx.AsyncClient, doi: str, on_cand=None) -> list[dict]:
    """针对单个 DOI 汇总所有合法开放全文地址。on_cand：每找到一个新地址就立即回调（下载时边查边下）。"""
    if (hit := _OA_CACHE.get(doi)) and time.time() - hit[0] < 600:
        if on_cand:
            for x in hit[1]:
                on_cand(x)
        return hit[1]
    cands: list[dict] = []
    seen: set[str] = set()

    def add(url: str, via: str):
        if not url or url in seen:
            return
        seen.add(url)
        x = {"url": url, "via": via}
        cands.append(x)
        if on_cand:
            on_cand(x)
        # PMC / Europe PMC 网页对程序访问会弹人机验证；同一篇文章改走 NLM 官方的 AWS 开放数据集
        if m := PMC_RE.search(url):
            add_pmc(m.group(1))

    def add_pmc(num: str | None):
        if num:
            add(f"pmc-s3:PMC{num}", "PMC 开放数据集 (NLM 官方, AWS)")

    async def unpaywall():
        if not CONTACT_EMAIL:
            return
        r = await c.get(f"https://api.unpaywall.org/v2/{quote(doi)}", params={"email": CONTACT_EMAIL})
        if r.status_code == 200:
            for loc in r.json().get("oa_locations") or []:
                if loc.get("url_for_pdf"):
                    add(loc["url_for_pdf"], f"Unpaywall ({loc.get('host_type')}, {loc.get('version')})")

    async def openalex():
        r = await c.get(f"https://api.openalex.org/works/doi:{doi}")
        if r.status_code == 200:
            pm = (r.json().get("ids") or {}).get("pmcid") or ""   # 形如 .../pmc/articles/7102627（可能不带 PMC 前缀）
            if m := re.search(r"(?:PMC)?(\d{4,})/?$", pm):
                add_pmc(m.group(1))
            for loc in r.json().get("locations") or []:
                if loc.get("is_oa") and loc.get("pdf_url"):
                    add(loc["pdf_url"], f"OpenAlex ({(loc.get('source') or {}).get('display_name', 'repo')})")

    async def idconv():  # NCBI 官方 DOI → PMCID 转换，很快
        r = await c.get("https://pmc.ncbi.nlm.nih.gov/tools/idconv/api/v1/articles/",
                        params={"ids": doi, "format": "json", "tool": "litsearch"})
        if r.status_code == 200:
            for rec in r.json().get("records") or []:
                if m := PMC_RE.search(rec.get("pmcid") or ""):
                    add_pmc(m.group(1))

    async def europepmc():
        r = await c.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search",
                        params={"query": f'DOI:"{doi}"', "format": "json", "resultType": "lite"})
        if r.status_code == 200:
            for d in r.json().get("resultList", {}).get("result", []):
                if m := PMC_RE.search(d.get("pmcid") or ""):
                    add_pmc(m.group(1))
                    if d.get("isOpenAccess") == "Y":
                        add(f"https://europepmc.org/articles/{d['pmcid']}?pdf=render", "Europe PMC")

    async def doaj():
        dq = quote(f'doi:"{doi}"', safe="")
        r = await c.get(f"https://doaj.org/api/search/articles/{dq}", params={"pageSize": 3})
        if r.status_code == 200:
            for it in r.json().get("results", []):
                for l in (it.get("bibjson") or {}).get("link") or []:
                    kind = (l.get("content_type") or "网页").upper()
                    add(l.get("url"), f"DOAJ ({'PDF' if kind == 'PDF' else '网页全文'})")

    async def core():
        if not CORE_API_KEY:
            return
        r = await c.get("https://api.core.ac.uk/v3/search/works/", headers=_core_headers(),
                        params={"q": f'doi:"{doi}"', "limit": 5})
        if r.status_code == 200:
            for w in r.json().get("results", []):
                if w.get("downloadUrl") and norm_doi(w.get("doi")) == doi:
                    add(w["downloadUrl"], "CORE (机构仓储)")

    async def guard(f):  # 每个来源最多等 8 秒；最近失败过的只等 4 秒
        key = "oa:" + f.__name__
        try:
            await asyncio.wait_for(f(), 4.0 if time.time() - _SRC_FAIL.get(key, 0) < 300 else 8.0)
            _SRC_FAIL.pop(key, None)
        except Exception:
            _SRC_FAIL[key] = time.time()
            raise
    await asyncio.gather(*(guard(f) for f in (unpaywall, openalex, idconv, europepmc, doaj, core)),
                         return_exceptions=True)
    cands.sort(key=lambda x: (not x["url"].startswith("pmc-s3:"), "网页" in x["via"]))
    _OA_CACHE[doi] = (time.time(), cands)
    if len(_OA_CACHE) > 2000:
        _OA_CACHE.pop(next(iter(_OA_CACHE)))
    return cands


PMC_RE = re.compile(r"PMC(\d{4,})", re.I)
_OA_CACHE: dict[str, tuple[float, list[dict]]] = {}
PMC_S3 = "https://pmc-oa-opendata.s3.amazonaws.com"
MAX_PDF = 150 * 1024 * 1024
CHALLENGE_MARKERS = (b"Just a moment", b"RecaptchaChallenge", b"cf-chl", b"challenge-platform", b"Preparing to download")


async def _pmc_s3_url(c: httpx.AsyncClient, pmcid: str) -> str | None:
    """在 PMC 开放数据集里找该文章最新版本的 PDF。"""
    r = await c.get(PMC_S3 + "/", params={"list-type": "2", "prefix": f"{pmcid}.", "max-keys": "100"})
    if r.status_code != 200:
        return None
    keys = re.findall(r"<Key>([^<]+\.pdf)</Key>", r.text)
    main = [k for k in keys if re.fullmatch(rf"{pmcid}\.(\d+)/{pmcid}\.\1\.pdf", k)]
    pick = max(main or keys, key=lambda k: int(re.search(r"\.(\d+)/", k).group(1)), default=None)
    return f"{PMC_S3}/{pick}" if pick else None


async def _fetch_pdf(c: httpx.AsyncClient, url: str, depth: int = 0) -> bytes:
    """取回一个 PDF；HTML 落地页里有 citation_pdf_url 时再跟一次。失败抛 ValueError（中文原因）。"""
    if url.startswith("pmc-s3:"):
        real = await _pmc_s3_url(c, url[7:])
        if not real:
            raise ValueError("开放数据集中没有这篇")
        url = real
    async with c.stream("GET", url, headers={"Accept": "application/pdf,text/html;q=0.8,*/*;q=0.5"}) as r:
        if r.status_code != 200:
            raise ValueError(f"HTTP {r.status_code}")
        buf = bytearray()
        async for chunk in r.aiter_bytes():
            buf += chunk
            if len(buf) > MAX_PDF:
                raise ValueError("文件过大")
            if len(buf) >= 5 and not buf.startswith(b"%PDF-") and len(buf) > 400_000:
                break  # 不是 PDF 的大网页，不必下完
        final = str(r.url)
    data = bytes(buf)
    if data.startswith(b"%PDF-"):
        return data
    if any(m in data[:20000] for m in CHALLENGE_MARKERS):
        raise ValueError("站点要求人机验证，需在浏览器中打开")
    if depth == 0:
        m = re.search(rb'<meta[^>]+name=["\']citation_pdf_url["\'][^>]+content=["\']([^"\']+)', data, re.I) \
            or re.search(rb'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']citation_pdf_url', data, re.I)
        if m:
            return await _fetch_pdf(c, urljoin(final, html.unescape(m.group(1).decode("utf-8", "ignore"))), 1)
    raise ValueError("返回的不是 PDF")


@app.get("/api/fulltext")
async def fulltext(doi: str):
    doi = norm_doi(doi)
    if not doi:
        raise HTTPException(400, "需要 DOI")
    c = client()
    async def pub():
        try:
            return await asyncio.wait_for(resolve_publisher(c, doi), 8.0)
        except Exception:
            return None
    oa, publisher = await asyncio.gather(find_oa(c, doi), pub())

    async def show(x):  # 开放数据集条目换成可直接在浏览器打开的地址
        if not x["url"].startswith("pmc-s3:"):
            return x
        try:
            u = await asyncio.wait_for(_pmc_s3_url(c, x["url"][7:]), SOURCE_TIMEOUT)
        except Exception:
            u = None
        return {**x, "url": u} if u else None
    oa = [x for x in await asyncio.gather(*(show(x) for x in oa)) if x]
    return {
        "doi": doi,
        "oa": oa,
        "publisher_url": publisher,
        "gateway_url": gateway_url(publisher) if publisher else None,
        "institution_login": institution_login(publisher) if publisher else None,
        "cached": (DL_DIR / f"{safe_name(doi)}.pdf").exists(),
    }


# 中转/跳板域名 → 真正的全文平台。网关只代理全文平台本身，不代理这些中转域名。
_HOP_REWRITES = [
    (re.compile(r"^https?://linkinghub\.elsevier\.com/retrieve/pii/(\w+)", re.I),
     r"https://www.sciencedirect.com/science/article/pii/\1"),
    (re.compile(r"^https?://(?:dx\.)?doi\.org/", re.I), None),
]


async def resolve_publisher(c: httpx.AsyncClient, doi: str) -> str | None:
    """沿 doi.org 的跳转链逐跳解析到最终的全文平台地址（不下载正文）。"""
    url = f"https://doi.org/{doi}"
    for _ in range(6):
        try:
            r = await c.get(url, follow_redirects=False)
        except Exception:
            break
        loc = r.headers.get("location")
        if not (300 <= r.status_code < 400 and loc):
            break
        url = str(httpx.URL(url).join(loc))
        for pat, rep in _HOP_REWRITES:
            if rep and pat.match(url):
                return pat.sub(rep, url)
    return None if "doi.org/" in url else url


def institution_login(url: str) -> dict | None:
    """出版商的「机构登录 / CARSI」入口：学校若开通了 CARSI，可用统一身份认证登录。"""
    host = urlsplit(url).hostname or ""
    q = quote(url, safe="")
    if host.endswith("sciencedirect.com"):
        return {"name": "ScienceDirect 机构登录", "url": f"https://www.sciencedirect.com/user/institution/login?targetURL={q}"}
    if host.endswith("springer.com") or host.endswith("nature.com"):
        return {"name": "Springer Nature 机构登录", "url": f"https://wayf.springernature.com/?redirect_uri={q}"}
    if host.endswith("wiley.com"):
        path = quote(urlsplit(url).path, safe="")
        return {"name": "Wiley 机构登录", "url": f"https://onlinelibrary.wiley.com/action/ssostart?redirectUri={path}"}
    return None


def safe_name(doi: str) -> str:
    return re.sub(r"[^0-9A-Za-z._-]", "_", doi)[:150]


@app.get("/api/download")
async def download(doi: str):
    """仅下载开放获取 PDF：边查找边并发尝试各来源，校验 %PDF 头后缓存。"""
    doi = norm_doi(doi)
    if not doi:
        raise HTTPException(400, "需要 DOI")
    path = DL_DIR / f"{safe_name(doi)}.pdf"
    if path.exists():
        return FileResponse(path, media_type="application/pdf", filename=path.name)
    errors: list[str] = []
    async with httpx.AsyncClient(timeout=DL_TIMEOUT, headers={"User-Agent": UA}, follow_redirects=True,
                                 limits=httpx.Limits(max_connections=12)) as c:
        async def attempt(cand):
            try:
                return await asyncio.wait_for(_fetch_pdf(c, cand["url"]), DL_EACH)
            except asyncio.TimeoutError:
                errors.append(f"{cand['via']}: 超时")
            except ValueError as e:
                errors.append(f"{cand['via']}: {e}")
            except Exception as e:
                errors.append(f"{cand['via']}: {type(e).__name__}")
            return None

        # 边查边下：每找到一个来源立刻开始尝试，谁先拿到真 PDF 就用谁
        tasks: list[asyncio.Task] = []
        done_q: asyncio.Queue = asyncio.Queue()

        def on_cand(x):
            t = asyncio.create_task(attempt(x))
            t.add_done_callback(done_q.put_nowait)
            tasks.append(t)

        finder = asyncio.create_task(find_oa(c, doi, on_cand))
        data, cands, finished = None, [], 0
        try:
            while True:
                if finder.done() and finished == len(tasks):
                    break
                getter = asyncio.create_task(done_q.get())
                await asyncio.wait({getter, finder} if not finder.done() else {getter},
                                   return_when=asyncio.FIRST_COMPLETED)
                if not getter.done():
                    getter.cancel()
                    continue
                finished += 1
                t = getter.result()
                if not t.cancelled() and (data := t.result()):
                    break
            if finder.done() and not finder.cancelled() and not finder.exception():
                cands = finder.result()
        finally:
            finder.cancel()
            for t in tasks:
                t.cancel()
    if data:
        tmp = path.with_suffix(".part")
        tmp.write_bytes(data)
        tmp.replace(path)
        return FileResponse(path, media_type="application/pdf", filename=path.name)
    browser = [x for x in (cands or _OA_CACHE.get(doi, (0, []))[1]) if not x["url"].startswith("pmc-s3:")]
    raise HTTPException(404, {"msg": "服务器没能直接取回 PDF（部分站点要求人机验证）。已为你准备好在浏览器中打开的链接。",
                              "tried": errors, "open_url": browser[0]["url"] if browser else None})


# 南华大学智能资源网关「资源导航」中与期刊论文全文相关的平台（2026-12 从导航页读取）。
# search: 用 {q} 代入检索词；为 None 表示只能打开首页，需手动粘贴标题/DOI 检索。
SCHOOL_PLATFORMS = [
    {"id": "cnki", "name": "中国知网 CNKI", "lang": "zh",
     "search": "https://kns.cnki.net/kns8s/defaultresult/index?kw={q}",
     "note": "中文全文下载；也收录部分外文题录"},
    {"id": "zhizhen", "name": "超星发现", "lang": "any",
     "search": "http://ss.zhizhen.com/s?sw={q}",
     "note": "中外文发现系统，外文常可「文献传递」到邮箱"},
    {"id": "ebsco", "name": "EBSCO ASU/BSC", "lang": "en",
     "search": "http://search.ebscohost.com/login.aspx?direct=true&db=asn&db=bth&bquery={q}&type=1&site=ehost-live&authtype=ip",
     "note": "外文期刊全文"},
    {"id": "pubmed_local", "name": "本地PubMed检索", "lang": "en",
     "search": None, "home": "https://www.tsgyun.com", "note": "医学外文，打开后粘贴标题/PMID 检索"},
    {"id": "cspmmed", "name": "中科医库", "lang": "en",
     "search": None, "home": "https://medline.cspmmed.com", "note": "医学外文，打开后粘贴标题检索"},
    {"id": "hnlat", "name": "纬度文献互助", "lang": "any",
     "search": None, "home": "http://paper.hnlat.com/", "note": "文献互助/传递，打开后粘贴 DOI 求助"},
    {"id": "cnki_x", "name": "知网研学", "lang": "zh",
     "search": None, "home": "https://x.cnki.net/search", "note": ""},
    {"id": "wos", "name": "Web of Science", "lang": "en",
     "search": None, "home": "http://www.webofknowledge.com", "note": "引文检索，不含全文"},
    {"id": "ieee", "name": "IEEE Xplore", "lang": "en",
     "search": "https://ieeexplore.ieee.org/search/searchresult.jsp?queryText={q}", "note": "工程类外文全文"},
]


def school_links(q: str, lang: str | None = None) -> list[dict]:
    kw = quote(q)
    out = []
    for p in SCHOOL_PLATFORMS:
        if lang and p["lang"] not in ("any", lang):
            continue
        direct = p["search"].format(q=kw) if p["search"] else p["home"]
        out.append({"id": p["id"], "name": p["name"], "note": p["note"],
                    "searchable": bool(p["search"]), "url": gateway_url(direct)})
    return out


def is_chinese(s: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", s or ""))


@app.get("/api/gateway-links")
async def gateway_links(q: str):
    """关键词级别：在学校订购的平台里检索同一组关键词。"""
    return school_links(q)


@app.get("/api/school-links")
async def article_school_links(title: str, doi: str | None = None):
    """单篇文章级别：按标题在学校平台中定位这篇文章（中文文章优先知网，外文优先超星/EBSCO/医学库）。"""
    lang = "zh" if is_chinese(title) else "en"
    return {"lang": lang, "copy_text": doi or title, "links": school_links(title, lang)}


@app.get("/api/config")
async def config():
    return {"unpaywall": bool(CONTACT_EMAIL), "gateway_base": GATEWAY_BASE, "s2_key": bool(S2_API_KEY),
            "core_key": bool(CORE_API_KEY)}


@app.get("/", response_class=HTMLResponse)
async def index():
    return (ROOT / "static" / "index.html").read_text(encoding="utf-8")
