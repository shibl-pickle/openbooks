#!/usr/bin/env python3
"""
openbooks — Legal & Free Open-Access Book / Paper CLI & MCP Server.

Searches and retrieves only from legitimate, public-domain, open-access,
and official bibliographic sources (zero cost, no login required, no shadow libraries):
  - Open Library (worldwide catalog & ISBN)
  - Internet Archive (explicitly licensed PD / CC texts only)
  - Aozora Bunko (Japanese public-domain literature)
  - openBD (Japanese ISBN metadata, TOC & blurbs)
  - CiNii Books (Japanese academic & library holdings)
  - OpenAlex (open-access scholarly books & papers)
  - arXiv (open-access preprints & monographs)
  - J-STAGE (Japanese scholarly articles)
  - Crossref (DOI & ISBN bibliographic metadata)
"""

import argparse
import concurrent.futures
import csv
import datetime
import io
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

VERSION = "1.0.0"
USER_AGENT = f"OpenBooksCLI/{VERSION} (Legal-OA-Only)"

WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BOOKS_DIR = WORKSPACE_ROOT / "downloads" / "books"
CACHE_DIR = DEFAULT_BOOKS_DIR / ".cache"
SHELF_FILE = DEFAULT_BOOKS_DIR / "library.json"
AOZORA_CATALOG_ZIP_URL = "https://www.aozora.gr.jp/index_pages/list_person_all_extended_utf8.zip"
AOZORA_CACHE_CSV = CACHE_DIR / "aozora_catalog.csv"

ALLOWED_DOWNLOAD_SCHEMES = ("aozora:", "archive:", "arxiv:", "openalex:")


def _http_get(url: str, timeout: int = 18, headers: dict | None = None) -> bytes:
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _http_get_json(url: str, timeout: int = 18) -> dict | list:
    raw = _http_get(url, timeout=timeout)
    return json.loads(raw.decode("utf-8", errors="replace"))


def _has_japanese(text: str) -> bool:
    return bool(re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", text))


def _sanitize_filename(name: str, max_len: int = 80) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name).strip(" ._")
    if not cleaned:
        cleaned = "untitled"
    return cleaned[:max_len]


# ---------------------------------------------------------------------------
# Shelf / Library ledger
# ---------------------------------------------------------------------------

def _load_shelf() -> dict:
    if SHELF_FILE.exists():
        try:
            return json.loads(SHELF_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"version": 1, "items": []}


def _save_shelf(data: dict) -> None:
    DEFAULT_BOOKS_DIR.mkdir(parents=True, exist_ok=True)
    SHELF_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _upsert_shelf_item(item: dict) -> None:
    shelf = _load_shelf()
    items = shelf.get("items", [])
    items = [x for x in items if x.get("id") != item.get("id")]
    items.insert(0, item)
    shelf["items"] = items
    _save_shelf(shelf)


# ---------------------------------------------------------------------------
# Source Adapters: Search
# ---------------------------------------------------------------------------

def _ensure_aozora_catalog(force_refresh: bool = False) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if AOZORA_CACHE_CSV.exists() and not force_refresh:
        age = datetime.datetime.now().timestamp() - AOZORA_CACHE_CSV.stat().st_mtime
        if age < 86400 * 3:
            return AOZORA_CACHE_CSV
    zbytes = _http_get(AOZORA_CATALOG_ZIP_URL, timeout=30)
    with zipfile.ZipFile(io.BytesIO(zbytes)) as zf:
        csv_name = zf.namelist()[0]
        with zf.open(csv_name) as src:
            AOZORA_CACHE_CSV.write_bytes(src.read())
    return AOZORA_CACHE_CSV


def search_aozora(query: str, count: int = 10, oa_only: bool = False) -> list[dict]:
    csv_path = _ensure_aozora_catalog()
    terms = [t.lower() for t in re.split(r"\s+", query.strip()) if t]
    results = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            if row.get("作品著作権フラグ", "").strip() != "なし":
                continue
            title = row.get("作品名", "").strip()
            subtitle = row.get("副題", "").strip()
            author = f"{row.get('姓', '').strip()} {row.get('名', '').strip()}".strip()
            haystack = f"{title} {subtitle} {row.get('作品名読み', '')} {author} {row.get('姓読み', '')} {row.get('名読み', '')}".lower()
            if not all(t in haystack for t in terms):
                continue
            txt_zip = row.get("テキストファイルURL", "").strip()
            html_url = row.get("XHTML/HTMLファイルURL", "").strip()
            if oa_only and not (txt_zip or html_url):
                continue
            book_id = row.get("作品ID", "").strip()
            full_title = f"{title} ({subtitle})" if subtitle else title
            results.append({
                "id": f"aozora:{book_id}",
                "source": "aozora",
                "type": "book",
                "title": full_title,
                "authors": [author] if author else [],
                "year": (row.get("公開日") or "")[:4],
                "language": "ja",
                "license": "Public Domain (青空文庫 著作権なし)",
                "oa_downloadable": bool(txt_zip or html_url),
                "url": row.get("図書カードURL", "").strip(),
                "download_url": txt_zip or html_url,
            })
            if len(results) >= count:
                break
    return results


def search_openlibrary(query: str, count: int = 10, oa_only: bool = False) -> list[dict]:
    q = urllib.parse.quote(query)
    url = f"https://openlibrary.org/search.json?q={q}&limit={min(count * 2, 30)}"
    data = _http_get_json(url)
    results = []
    for doc in data.get("docs", []):
        ia_ids = doc.get("ia") or []
        pub_year = doc.get("first_publish_year")
        is_pd_year = isinstance(pub_year, int) and pub_year <= 1930
        has_fulltext = bool(doc.get("public_scan_b")) and len(ia_ids) > 0 and is_pd_year
        if oa_only and not has_fulltext:
            continue
        ol_key = doc.get("key", "").replace("/works/", "")
        isbns = doc.get("isbn") or []
        results.append({
            "id": f"archive:{ia_ids[0]}" if has_fulltext else f"ol:{ol_key}",
            "source": "openlibrary",
            "type": "book",
            "title": doc.get("title", "Untitled"),
            "authors": (doc.get("author_name") or [])[:3],
            "year": str(pub_year or ""),
            "language": ",".join((doc.get("language") or [])[:3]),
            "isbn": isbns[0] if isbns else "",
            "license": "Public Domain Scan (<=1930) via IA" if has_fulltext else "Catalog Metadata Only",
            "oa_downloadable": has_fulltext,
            "url": f"https://openlibrary.org{doc.get('key', '')}",
            "download_url": f"https://archive.org/details/{ia_ids[0]}" if has_fulltext else "",
        })
        if len(results) >= count:
            break
    return results


TRUSTED_IA_COLLECTIONS = {"gutenberg", "arxiv", "biodiversity", "nasa", "smithsonian"}


def _is_trusted_ia_item(collections: list[str], year_val) -> bool:
    col_set = {c.lower() for c in collections if isinstance(c, str)}
    if col_set & {"inlibrary", "printdisabled", "lending"}:
        return False
    if col_set & TRUSTED_IA_COLLECTIONS:
        return True
    try:
        y = int(str(year_val)[:4])
        if 1400 <= y <= 1930:
            return True
    except Exception:
        pass
    return False


def search_archive(query: str, count: int = 10, oa_only: bool = True) -> list[dict]:
    # Strict filter: trusted institutional/OA collections OR pre-1930 public domain scans; exclude lending
    safe_q = (
        f"({query}) AND mediatype:texts "
        f"AND (collection:(gutenberg OR arxiv OR biodiversity OR nasa OR smithsonian) OR year:[1400 TO 1930]) "
        f"AND NOT collection:inlibrary AND NOT collection:printdisabled"
    )
    params = urllib.parse.urlencode([
        ("q", safe_q),
        ("fl[]", "identifier"),
        ("fl[]", "title"),
        ("fl[]", "creator"),
        ("fl[]", "year"),
        ("fl[]", "language"),
        ("fl[]", "collection"),
        ("fl[]", "licenseurl"),
        ("sort[]", "downloads desc"),
        ("rows", str(count)),
        ("output", "json"),
    ])
    url = f"https://archive.org/advancedsearch.php?{params}"
    data = _http_get_json(url)
    docs = data.get("response", {}).get("docs", [])
    results = []
    for d in docs:
        ident = d.get("identifier", "")
        cols = d.get("collection") or []
        if isinstance(cols, str):
            cols = [cols]
        if not _is_trusted_ia_item(cols, d.get("year")):
            continue
        creator = d.get("creator")
        if isinstance(creator, list):
            authors = creator[:3]
        elif isinstance(creator, str) and creator:
            authors = [creator]
        else:
            authors = []
        lang = d.get("language")
        if isinstance(lang, list):
            lang = ",".join(lang[:2])
        results.append({
            "id": f"archive:{ident}",
            "source": "archive",
            "type": "book",
            "title": d.get("title", ident),
            "authors": authors,
            "year": str(d.get("year") or ""),
            "language": str(lang or ""),
            "license": d.get("licenseurl") or "Public Domain / Trusted OA Collection",
            "oa_downloadable": True,
            "url": f"https://archive.org/details/{ident}",
            "download_url": f"https://archive.org/details/{ident}",
        })
    return results


def search_cinii(query: str, count: int = 10, oa_only: bool = False) -> list[dict]:
    if oa_only:
        return []
    q = urllib.parse.quote(query)
    url = f"https://ci.nii.ac.jp/books/opensearch/search?q={q}&format=json&count={count}"
    data = _http_get_json(url)
    graph = data.get("@graph") or []
    items = graph[0].get("items", []) if graph else []
    results = []
    for it in items:
        ncid = (it.get("@id") or "").rstrip("/").split("/")[-1]
        creator = it.get("dc:creator", "")
        if isinstance(creator, list):
            authors = creator
        elif creator:
            authors = [creator]
        else:
            authors = []
        isbn = ""
        for part in it.get("dcterms:hasPart") or []:
            pid = part.get("@id", "")
            if pid.startswith("urn:isbn:"):
                isbn = pid.replace("urn:isbn:", "")
                break
        results.append({
            "id": f"cinii:{ncid}",
            "source": "cinii",
            "type": "book",
            "title": it.get("title", "Untitled"),
            "authors": authors,
            "year": str(it.get("dc:date") or it.get("prism:publicationDate") or ""),
            "language": "ja",
            "isbn": isbn,
            "publisher": ", ".join(it.get("dc:publisher") or []),
            "license": "Catalog Metadata Only (CiNii Books)",
            "oa_downloadable": False,
            "url": it.get("@id", ""),
            "download_url": "",
        })
    return results


def search_openalex(query: str, count: int = 10, oa_only: bool = False, work_type: str = "all") -> list[dict]:
    filters = []
    if work_type == "book":
        filters.append("type:book")
    if oa_only:
        filters.append("is_oa:true")
    params = {
        "search": query,
        "per-page": str(count),
    }
    if filters:
        params["filter"] = ",".join(filters)
    api_key = os.environ.get("OPENALEX_API_KEY", "").strip()
    if api_key:
        params["api_key"] = api_key
    url = "https://api.openalex.org/works?" + urllib.parse.urlencode(params)
    data = _http_get_json(url, timeout=25)
    results = []
    for w in data.get("results", []):
        wid = (w.get("id") or "").split("/")[-1]
        oa = w.get("open_access") or {}
        best = w.get("best_oa_location") or {}
        pdf_url = best.get("pdf_url") or ""
        landing = best.get("landing_page_url") or w.get("doi") or w.get("id") or ""
        authors = []
        for a in (w.get("authorships") or [])[:3]:
            name = (a.get("author") or {}).get("display_name")
            if name:
                authors.append(name)
        results.append({
            "id": f"openalex:{wid}",
            "source": "openalex",
            "type": w.get("type") or "article",
            "title": w.get("display_name") or "Untitled",
            "authors": authors,
            "year": str(w.get("publication_year") or ""),
            "language": w.get("language") or "",
            "doi": (w.get("doi") or "").replace("https://doi.org/", ""),
            "license": f"OA ({oa.get('oa_status', 'open')})" if oa.get("is_oa") else "Closed / Metadata Only",
            "oa_downloadable": bool(oa.get("is_oa") and pdf_url),
            "url": landing,
            "download_url": pdf_url,
        })
    return results


def search_arxiv(query: str, count: int = 10, oa_only: bool = False) -> list[dict]:
    q = urllib.parse.quote(f"all:{query}")
    url = f"https://export.arxiv.org/api/query?search_query={q}&max_results={count}"
    raw = _http_get(url)
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    root = ET.fromstring(raw)
    results = []
    for entry in root.findall("atom:entry", ns):
        eid_url = (entry.findtext("atom:id", "", ns) or "").strip()
        arxiv_id = eid_url.split("/abs/")[-1] if "/abs/" in eid_url else eid_url.split("/")[-1]
        title = re.sub(r"\s+", " ", (entry.findtext("atom:title", "", ns) or "").strip())
        authors = [a.findtext("atom:name", "", ns).strip() for a in entry.findall("atom:author", ns)][:3]
        published = (entry.findtext("atom:published", "", ns) or "")[:4]
        pdf_url = f"https://arxiv.org/pdf/{arxiv_id}.pdf"
        results.append({
            "id": f"arxiv:{arxiv_id}",
            "source": "arxiv",
            "type": "paper",
            "title": title,
            "authors": authors,
            "year": published,
            "language": "en",
            "license": "arXiv Open Access",
            "oa_downloadable": True,
            "url": eid_url,
            "download_url": pdf_url,
        })
    return results


def search_jstage(query: str, count: int = 10, oa_only: bool = False) -> list[dict]:
    url = "https://api.jstage.jst.go.jp/searchapi/do?" + urllib.parse.urlencode({
        "service": "3",
        "text": query,
        "count": str(count),
    })
    raw = _http_get(url)
    ns = {
        "atom": "http://www.w3.org/2005/Atom",
        "prism": "http://prismstandard.org/namespaces/basic/2.0/",
    }
    root = ET.fromstring(raw)
    results = []
    for entry in root.findall("atom:entry", ns):
        title = (entry.findtext("atom:title", "", ns) or "").strip()
        link_el = entry.find("atom:link", ns)
        link = link_el.attrib.get("href", "") if link_el is not None else ""
        doi = (entry.findtext("prism:doi", "", ns) or "").strip()
        pub_year = (entry.findtext("prism:publicationDate", "", ns) or "")[:4]
        authors = [a.findtext("atom:name", "", ns).strip() for a in entry.findall("atom:author", ns)][:3]
        results.append({
            "id": f"jstage:{doi or link.split('/')[-1]}",
            "source": "jstage",
            "type": "paper",
            "title": title,
            "authors": authors,
            "year": pub_year,
            "language": "ja",
            "doi": doi,
            "license": "J-STAGE (Check article page for OA PDF)",
            "oa_downloadable": False,
            "url": link,
            "download_url": "",
        })
    return results


def search_crossref(query: str, count: int = 10, oa_only: bool = False, work_type: str = "all") -> list[dict]:
    if oa_only:
        return []
    params = {"query": query, "rows": str(count)}
    if work_type == "book":
        params["filter"] = "type:book"
    url = "https://api.crossref.org/works?" + urllib.parse.urlencode(params)
    data = _http_get_json(url)
    results = []
    for it in data.get("message", {}).get("items", []):
        doi = it.get("DOI", "")
        titles = it.get("title") or ["Untitled"]
        authors = []
        for a in (it.get("author") or [])[:3]:
            nm = f"{a.get('given', '')} {a.get('family', '')}".strip()
            if nm:
                authors.append(nm)
        year = ""
        issued = (it.get("issued") or {}).get("date-parts") or []
        if issued and issued[0]:
            year = str(issued[0][0])
        isbns = it.get("ISBN") or []
        results.append({
            "id": f"crossref:{doi}",
            "source": "crossref",
            "type": it.get("type") or "book",
            "title": titles[0],
            "authors": authors,
            "year": year,
            "isbn": isbns[0] if isbns else "",
            "doi": doi,
            "license": "Crossref Bibliographic Metadata",
            "oa_downloadable": False,
            "url": it.get("URL") or f"https://doi.org/{doi}",
            "download_url": "",
        })
    return results


# ---------------------------------------------------------------------------
# ISBN Lookup (openBD + Open Library + Crossref)
# ---------------------------------------------------------------------------

def lookup_isbn(isbn_raw: str) -> dict:
    isbn = re.sub(r"[^0-9Xx]", "", isbn_raw).upper()
    out = {"isbn": isbn, "sources": {}, "merged": {}}

    def _get_openbd():
        d = _http_get_json(f"https://api.openbd.jp/v1/get?isbn={isbn}")
        if d and d[0]:
            s = d[0].get("summary") or {}
            onix = d[0].get("onix") or {}
            texts = []
            for tc in (onix.get("CollateralDetail") or {}).get("TextContent") or []:
                if tc.get("Text"):
                    texts.append({"type": tc.get("TextType"), "text": tc.get("Text")})
            return {"summary": s, "collateral_texts": texts}
        return None

    def _get_openlibrary():
        d = _http_get_json(f"https://openlibrary.org/api/books?bibkeys=ISBN:{isbn}&format=json&jscmd=data")
        return d.get(f"ISBN:{isbn}")

    def _get_crossref():
        d = _http_get_json(f"https://api.crossref.org/works?filter=isbn:{isbn}&rows=2")
        items = d.get("message", {}).get("items", [])
        return items[0] if items else None

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        f_bd = ex.submit(_get_openbd)
        f_ol = ex.submit(_get_openlibrary)
        f_cr = ex.submit(_get_crossref)
        for name, fut in [("openbd", f_bd), ("openlibrary", f_ol), ("crossref", f_cr)]:
            try:
                res = fut.result()
                if res:
                    out["sources"][name] = res
            except Exception as e:
                out["sources"][f"{name}_error"] = str(e)

    merged = {"isbn": isbn, "title": "", "authors": [], "publisher": "", "pubdate": "", "cover": "", "description": "", "toc": "", "url": ""}
    if "openbd" in out["sources"]:
        s = out["sources"]["openbd"]["summary"]
        merged["title"] = s.get("title") or ""
        if s.get("author"):
            merged["authors"] = [s.get("author")]
        merged["publisher"] = s.get("publisher") or ""
        merged["pubdate"] = s.get("pubdate") or ""
        merged["cover"] = s.get("cover") or ""
        for t in out["sources"]["openbd"].get("collateral_texts", []):
            if t.get("type") in ("02", "03") and not merged["description"]:
                merged["description"] = t["text"]
            elif t.get("type") == "04" and not merged["toc"]:
                merged["toc"] = t["text"]
    if "openlibrary" in out["sources"]:
        ol = out["sources"]["openlibrary"]
        if not merged["title"]:
            merged["title"] = ol.get("title") or ""
        if not merged["authors"]:
            merged["authors"] = [a.get("name", "") for a in ol.get("authors", []) if a.get("name")]
        if not merged["publisher"] and ol.get("publishers"):
            merged["publisher"] = ol["publishers"][0].get("name", "")
        if not merged["pubdate"]:
            merged["pubdate"] = ol.get("publish_date") or ""
        if not merged["cover"] and ol.get("cover"):
            merged["cover"] = ol["cover"].get("large") or ol["cover"].get("medium") or ""
        merged["url"] = ol.get("url") or ""
    if "crossref" in out["sources"] and not merged["title"]:
        cr = out["sources"]["crossref"]
        merged["title"] = (cr.get("title") or [""])[0]
        merged["url"] = cr.get("URL") or ""
    out["merged"] = merged
    return out


# ---------------------------------------------------------------------------
# Legal Downloaders
# ---------------------------------------------------------------------------

def _clean_aozora_text(raw_text: str) -> str:
    # Remove ruby annotations like ｜漢字《かんじ》 or 《かんじ》 and ［＃...］ editorial notes
    t = re.sub(r"｜", "", raw_text)
    t = re.sub(r"《[^》]+》", "", t)
    t = re.sub(r"［＃[^］]+］", "", t)
    return t


def download_legal(target_id: str, out_dir: Path, fmt: str = "auto", clean_aozora: bool = True) -> dict:
    if not any(target_id.startswith(s) for s in ALLOWED_DOWNLOAD_SCHEMES):
        raise ValueError(
            f"Refused: '{target_id}' is not a permitted open/public-domain source. "
            f"Allowed prefixes: {', '.join(ALLOWED_DOWNLOAD_SCHEMES)}"
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    scheme, ident = target_id.split(":", 1)

    if scheme == "aozora":
        csv_path = _ensure_aozora_catalog()
        matched = None
        norm_id = ident.zfill(6) if ident.isdigit() else ident
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                rid = row.get("作品ID", "").strip()
                if rid == ident or rid == norm_id:
                    matched = row
                    break
        if not matched:
            raise ValueError(f"Aozora work ID not found: {ident}")
        if matched.get("作品著作権フラグ", "").strip() != "なし":
            raise ValueError(f"Refused: Aozora work {ident} is not marked copyright-free.")

        title = matched.get("作品名", "").strip()
        author = f"{matched.get('姓', '').strip()} {matched.get('名', '').strip()}".strip()
        txt_url = matched.get("テキストファイルURL", "").strip()
        html_url = matched.get("XHTML/HTMLファイルURL", "").strip()
        if not txt_url and not html_url:
            raise ValueError(f"No downloadable file URL found for Aozora work {ident}")

        saved_files = []
        if txt_url and fmt in ("auto", "txt"):
            zbytes = _http_get(txt_url, timeout=25)
            with zipfile.ZipFile(io.BytesIO(zbytes)) as zf:
                txt_members = [n for n in zf.namelist() if n.lower().endswith(".txt")]
                member = txt_members[0] if txt_members else zf.namelist()[0]
                raw_bytes = zf.read(member)
            enc = "cp932" if "ShiftJIS" in matched.get("テキストファイル符号化方式", "ShiftJIS") else "utf-8"
            decoded = raw_bytes.decode(enc, errors="replace")
            base = _sanitize_filename(f"aozora_{matched['作品ID']}_{title}_{author}")
            out_path = out_dir / f"{base}.txt"
            out_path.write_text(decoded, encoding="utf-8")
            saved_files.append(str(out_path))
            if clean_aozora:
                clean_path = out_dir / f"{base}_clean.txt"
                clean_path.write_text(_clean_aozora_text(decoded), encoding="utf-8")
                saved_files.append(str(clean_path))
        elif html_url:
            hbytes = _http_get(html_url, timeout=25)
            decoded = hbytes.decode("cp932", errors="replace")
            base = _sanitize_filename(f"aozora_{matched['作品ID']}_{title}")
            out_path = out_dir / f"{base}.html"
            out_path.write_text(decoded, encoding="utf-8")
            saved_files.append(str(out_path))

        record = {
            "id": f"aozora:{matched['作品ID']}",
            "source": "aozora",
            "title": title,
            "authors": [author] if author else [],
            "license": "Public Domain (青空文庫)",
            "files": saved_files,
            "downloaded_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "url": matched.get("図書カードURL", ""),
        }
        _upsert_shelf_item(record)
        return record

    if scheme == "arxiv":
        arxiv_id = ident.strip()
        pdf_url = f"https://arxiv.org/pdf/{arxiv_id}.pdf"
        # Fetch metadata quickly via arXiv API
        meta_raw = _http_get(f"https://export.arxiv.org/api/query?id_list={urllib.parse.quote(arxiv_id)}")
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        root = ET.fromstring(meta_raw)
        entry = root.find("atom:entry", ns)
        title = arxiv_id
        authors = []
        if entry is not None:
            t = entry.findtext("atom:title", "", ns)
            if t:
                title = re.sub(r"\s+", " ", t.strip())
            authors = [a.findtext("atom:name", "", ns).strip() for a in entry.findall("atom:author", ns)]

        pdf_bytes = _http_get(pdf_url, timeout=45)
        if not pdf_bytes.startswith(b"%PDF"):
            raise ValueError(f"Downloaded content from {pdf_url} is not a PDF")
        base = _sanitize_filename(f"arxiv_{arxiv_id}_{title}")
        out_path = out_dir / f"{base}.pdf"
        out_path.write_bytes(pdf_bytes)
        record = {
            "id": f"arxiv:{arxiv_id}",
            "source": "arxiv",
            "title": title,
            "authors": authors,
            "license": "arXiv Open Access",
            "files": [str(out_path)],
            "downloaded_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "url": f"https://arxiv.org/abs/{arxiv_id}",
        }
        _upsert_shelf_item(record)
        return record

    if scheme == "openalex":
        wid = ident.strip()
        api_url = f"https://api.openalex.org/works/{urllib.parse.quote(wid)}"
        api_key = os.environ.get("OPENALEX_API_KEY", "").strip()
        if api_key:
            api_url += f"?api_key={urllib.parse.quote(api_key)}"
        w = _http_get_json(api_url)
        oa = w.get("open_access") or {}
        best = w.get("best_oa_location") or {}
        pdf_url = best.get("pdf_url") or oa.get("oa_url") or ""
        if not oa.get("is_oa") or not pdf_url:
            raise ValueError(f"OpenAlex work {wid} is not marked Open Access with a downloadable PDF.")
        title = w.get("display_name") or wid
        authors = [(a.get("author") or {}).get("display_name") for a in (w.get("authorships") or []) if (a.get("author") or {}).get("display_name")]
        raw_bytes = _http_get(pdf_url, timeout=45)
        ext = ".pdf" if raw_bytes.startswith(b"%PDF") else ".html"
        if ext != ".pdf":
            raise ValueError(f"OpenAlex OA URL did not return a direct PDF ({pdf_url}); open in browser instead.")
        base = _sanitize_filename(f"openalex_{wid}_{title}")
        out_path = out_dir / f"{base}{ext}"
        out_path.write_bytes(raw_bytes)
        record = {
            "id": f"openalex:{wid}",
            "source": "openalex",
            "title": title,
            "authors": authors,
            "license": f"OA ({oa.get('oa_status', 'open')})",
            "files": [str(out_path)],
            "downloaded_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "url": best.get("landing_page_url") or w.get("id") or "",
        }
        _upsert_shelf_item(record)
        return record

    if scheme == "archive":
        ia_id = ident.strip()
        meta = _http_get_json(f"https://archive.org/metadata/{urllib.parse.quote(ia_id)}")
        md = meta.get("metadata") or {}
        collections = md.get("collection") or []
        if isinstance(collections, str):
            collections = [collections]
        # Strict legal guard: allow only trusted collections or <=1930 public-domain items, never lending/restricted
        if not _is_trusted_ia_item(collections, md.get("year") or md.get("date")):
            raise ValueError(
                f"Refused: Internet Archive item '{ia_id}' is either restricted/lending or not verified as pre-1930 PD / trusted OA collection."
            )

        files = meta.get("files") or []
        pref_order = ["epub", "pdf", "txt"] if fmt == "auto" else [fmt]
        chosen = None
        for want in pref_order:
            for f in files:
                name = f.get("name", "")
                if f.get("private") == "true":
                    continue
                if want == "epub" and name.lower().endswith(".epub"):
                    chosen = (name, ".epub")
                    break
                if want == "pdf" and name.lower().endswith(".pdf") and not name.lower().endswith("_text.pdf"):
                    chosen = (name, ".pdf")
                    break
                if want == "txt" and (name.lower().endswith("_djvu.txt") or name.lower().endswith(".txt")):
                    chosen = (name, ".txt")
                    break
            if chosen:
                break
        if not chosen:
            raise ValueError(f"No public EPUB/PDF/TXT file found in Internet Archive item '{ia_id}'.")

        dl_url = f"https://archive.org/download/{urllib.parse.quote(ia_id)}/{urllib.parse.quote(chosen[0])}"
        content = _http_get(dl_url, timeout=60)
        title = md.get("title") or ia_id
        creator = md.get("creator")
        authors = creator if isinstance(creator, list) else ([creator] if creator else [])
        base = _sanitize_filename(f"archive_{ia_id}_{title}")
        out_path = out_dir / f"{base}{chosen[1]}"
        out_path.write_bytes(content)
        record = {
            "id": f"archive:{ia_id}",
            "source": "archive",
            "title": title,
            "authors": authors,
            "license": md.get("licenseurl") or md.get("possible-copyright-status") or "Public Domain",
            "files": [str(out_path)],
            "downloaded_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "url": f"https://archive.org/details/{ia_id}",
        }
        _upsert_shelf_item(record)
        return record

    raise ValueError(f"Unsupported scheme: {scheme}")


# ---------------------------------------------------------------------------
# Offline EPUB / PDF Metadata Inspector & Safe EPUB Editor
# ---------------------------------------------------------------------------

def inspect_local_meta(file_path: Path) -> dict:
    if not file_path.exists():
        raise FileNotFoundError(f"File not found: {file_path}")
    stat = file_path.stat()
    info = {
        "file": str(file_path),
        "size_bytes": stat.st_size,
        "format": file_path.suffix.lower().lstrip("."),
    }
    if file_path.suffix.lower() == ".epub":
        with zipfile.ZipFile(file_path, "r") as zf:
            container_xml = zf.read("META-INF/container.xml")
            croot = ET.fromstring(container_xml)
            rf = croot.find(".//{urn:oasis:names:tc:opendocument:xmlns:container}rootfile")
            opf_path = rf.attrib["full-path"]
            opf_xml = zf.read(opf_path)
            oroot = ET.fromstring(opf_xml)
            dc_ns = "http://purl.org/dc/elements/1.1/"
            meta_el = oroot.find("{http://www.idpf.org/2007/opf}metadata")
            if meta_el is None:
                meta_el = oroot.find(".//metadata")
            scope = meta_el if meta_el is not None else oroot
            t_el = scope.find(f".//{{{dc_ns}}}title")
            l_el = scope.find(f".//{{{dc_ns}}}language")
            p_el = scope.find(f".//{{{dc_ns}}}publisher")
            d_el = scope.find(f".//{{{dc_ns}}}date")
            desc_el = scope.find(f".//{{{dc_ns}}}description")
            info["title"] = (t_el.text or "").strip() if t_el is not None and t_el.text else ""
            info["authors"] = [(e.text or "").strip() for e in scope.findall(f".//{{{dc_ns}}}creator") if e.text]
            info["language"] = (l_el.text or "").strip() if l_el is not None and l_el.text else ""
            info["publisher"] = (p_el.text or "").strip() if p_el is not None and p_el.text else ""
            info["date"] = (d_el.text or "").strip() if d_el is not None and d_el.text else ""
            info["description"] = (desc_el.text or "").strip() if desc_el is not None and desc_el.text else ""
            info["identifiers"] = [(e.text or "").strip() for e in scope.findall(f".//{{{dc_ns}}}identifier") if e.text]
            info["opf_path"] = opf_path
            info["file_count"] = len(zf.namelist())
    elif file_path.suffix.lower() == ".pdf":
        head = file_path.read_bytes()[:4096]
        m = re.search(rb"%PDF-(\d\.\d)", head)
        info["pdf_version"] = m.group(1).decode() if m else "unknown"
        tail = file_path.read_bytes()[-8192:]
        tm = re.search(rb"/Title\s*\(([^)]{1,200})\)", head + tail)
        if tm:
            info["embedded_title"] = tm.group(1).decode("latin-1", errors="replace")
    return info


def update_epub_meta(file_path: Path, title: str | None = None, authors: str | None = None, language: str | None = None, isbn: str | None = None) -> dict:
    if file_path.suffix.lower() != ".epub":
        raise ValueError("Metadata editing is supported for .epub files only.")
    with zipfile.ZipFile(file_path, "r") as zin:
        croot = ET.fromstring(zin.read("META-INF/container.xml"))
        rf = croot.find(".//{urn:oasis:names:tc:opendocument:xmlns:container}rootfile")
        opf_path = rf.attrib["full-path"]
        opf_bytes = zin.read(opf_path)

        ET.register_namespace("", "http://www.idpf.org/2007/opf")
        ET.register_namespace("dc", "http://purl.org/dc/elements/1.1/")
        oroot = ET.fromstring(opf_bytes)
        ns = {"opf": "http://www.idpf.org/2007/opf", "dc": "http://purl.org/dc/elements/1.1/"}
        meta_el = oroot.find("opf:metadata", ns)
        if meta_el is None:
            raise ValueError("Invalid EPUB OPF: missing metadata element")

        def _set_dc(tag_local: str, val: str):
            el = meta_el.find(f"{{http://purl.org/dc/elements/1.1/}}{tag_local}")
            if el is None:
                el = ET.SubElement(meta_el, f"{{http://purl.org/dc/elements/1.1/}}{tag_local}")
            el.text = val

        if title is not None:
            _set_dc("title", title)
        if language is not None:
            _set_dc("language", language)
        if authors is not None:
            for old in list(meta_el.findall("{http://purl.org/dc/elements/1.1/}creator")):
                meta_el.remove(old)
            for a in [x.strip() for x in authors.split("&") if x.strip()]:
                el = ET.SubElement(meta_el, "{http://purl.org/dc/elements/1.1/}creator")
                el.text = a
        if isbn is not None:
            el = ET.SubElement(meta_el, "{http://purl.org/dc/elements/1.1/}identifier")
            el.text = f"urn:isbn:{re.sub(r'[^0-9Xx]', '', isbn)}"

        new_opf = ET.tostring(oroot, encoding="utf-8", xml_declaration=True)
        fd, tmp_name = tempfile.mkstemp(suffix=".epub", dir=str(file_path.parent))
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            with zipfile.ZipFile(tmp_path, "w") as zout:
                for item in zin.infolist():
                    data = new_opf if item.filename == opf_path else zin.read(item.filename)
                    compress = zipfile.ZIP_STORED if item.filename == "mimetype" else zipfile.ZIP_DEFLATED
                    zout.writestr(item, data, compress_type=compress)
            tmp_path.replace(file_path)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink()
            raise
    return inspect_local_meta(file_path)


# ---------------------------------------------------------------------------
# Unified Search Dispatcher
# ---------------------------------------------------------------------------

def run_search(query: str, source: str = "auto", count: int = 8, oa_only: bool = False, work_type: str = "all") -> list[dict]:
    if source == "auto":
        if _has_japanese(query):
            targets = ["aozora", "cinii", "jstage", "openlibrary", "openalex"]
        else:
            targets = ["openlibrary", "archive", "openalex", "arxiv"]
    else:
        targets = [source]

    per_src = max(3, count if len(targets) == 1 else min(count, 5))
    fn_map = {
        "aozora": lambda: search_aozora(query, per_src, oa_only),
        "openlibrary": lambda: search_openlibrary(query, per_src, oa_only),
        "archive": lambda: search_archive(query, per_src, oa_only),
        "cinii": lambda: search_cinii(query, per_src, oa_only),
        "openalex": lambda: search_openalex(query, per_src, oa_only, work_type),
        "arxiv": lambda: search_arxiv(query, per_src, oa_only),
        "jstage": lambda: search_jstage(query, per_src, oa_only),
        "crossref": lambda: search_crossref(query, per_src, oa_only, work_type),
    }

    buckets = {s: [] for s in targets}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(targets)) as ex:
        futs = {ex.submit(fn_map[s]): s for s in targets if s in fn_map}
        for fut in concurrent.futures.as_completed(futs):
            src = futs[fut]
            try:
                buckets[src] = fut.result()
            except Exception as e:
                print(f"[warn] {src} search failed: {e}", file=sys.stderr)
    if source != "auto":
        return buckets.get(source, [])[:count]
    # Round-robin interleave across sources for balanced Japanese/English/OA visibility
    combined = []
    max_len = max((len(v) for v in buckets.values()), default=0)
    for i in range(max_len):
        for s in targets:
            lst = buckets.get(s, [])
            if i < len(lst):
                combined.append(lst[i])
    return combined[:max(count, len(targets) * 2)]


# ---------------------------------------------------------------------------
# Doctor
# ---------------------------------------------------------------------------

def run_doctor() -> list[dict]:
    checks = [
        ("OpenLibrary", "https://openlibrary.org/search.json?q=science&limit=1"),
        ("InternetArchive", "https://archive.org/advancedsearch.php?q=science&rows=1&output=json"),
        ("openBD", "https://api.openbd.jp/v1/get?isbn=9784003393512"),
        ("CiNiiBooks", "https://ci.nii.ac.jp/books/opensearch/search?q=science&format=json&count=1"),
        ("OpenAlex", "https://api.openalex.org/works?search=science&per-page=1"),
        ("arXiv", "https://export.arxiv.org/api/query?search_query=all:science&max_results=1"),
        ("J-STAGE", "https://api.jstage.jst.go.jp/searchapi/do?service=3&text=science&count=1"),
        ("Crossref", "https://api.crossref.org/works?query=science&rows=1"),
        ("AozoraBunko", AOZORA_CATALOG_ZIP_URL),
    ]

    def _probe(name, url):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT}, method="HEAD" if name == "AozoraBunko" else "GET")
            with urllib.request.urlopen(req, timeout=10) as r:
                return {"source": name, "ok": True, "status": r.status}
        except Exception as e:
            return {"source": name, "ok": False, "error": str(e)}

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(checks)) as ex:
        return list(ex.map(lambda pair: _probe(*pair), checks))


# ---------------------------------------------------------------------------
# Stdio MCP Server (JSON-RPC 2.0)
# ---------------------------------------------------------------------------

def run_mcp_server(read_only: bool = False) -> None:
    tools = [
        {
            "name": "openbooks_search",
            "description": "Search legal open-access books, public-domain literature, and scholarly papers across OpenLibrary, Internet Archive (licensed PD/CC), Aozora Bunko, CiNii Books, OpenAlex, arXiv, J-STAGE, and Crossref.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Title, author, keyword, or topic"},
                    "source": {"type": "string", "enum": ["auto", "openlibrary", "archive", "aozora", "cinii", "openalex", "arxiv", "jstage", "crossref"], "default": "auto"},
                    "oa_only": {"type": "boolean", "default": False, "description": "Filter to items with free legal full-text downloads"},
                    "count": {"type": "integer", "default": 8}
                },
                "required": ["query"]
            }
        },
        {
            "name": "openbooks_isbn",
            "description": "Look up full Japanese and international book metadata (title, TOC, blurb, publisher, cover) by ISBN via openBD, OpenLibrary, and Crossref.",
            "inputSchema": {
                "type": "object",
                "properties": {"isbn": {"type": "string"}},
                "required": ["isbn"]
            }
        },
        {
            "name": "openbooks_meta",
            "description": "Inspect metadata of a local EPUB or PDF file offline.",
            "inputSchema": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"]
            }
        },
        {
            "name": "openbooks_shelf_list",
            "description": "List saved legal books and papers in the local OpenBooks shelf ledger.",
            "inputSchema": {"type": "object", "properties": {}}
        }
    ]
    if not read_only:
        tools.extend([
            {
                "name": "openbooks_download",
                "description": "Download an open-access or public-domain book/paper from permitted legal sources (aozora:, archive:, arxiv:, openalex:) into downloads/books/.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "ID such as aozora:000081, arxiv:2401.00001, archive:..., or openalex:W..."},
                        "format": {"type": "string", "enum": ["auto", "epub", "pdf", "txt"], "default": "auto"}
                    },
                    "required": ["id"]
                }
            },
            {
                "name": "openbooks_shelf_note",
                "description": "Attach a reading/research note to an item in the local OpenBooks shelf.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "note": {"type": "string"}
                    },
                    "required": ["id", "note"]
                }
            }
        ])

    def _send(obj: dict):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        rid = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}

        if method == "initialize":
            _send({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "openbooks", "version": VERSION},
                },
            })
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": rid, "result": {"tools": tools}})
        elif method == "tools/call":
            tname = params.get("name")
            args = params.get("arguments") or {}
            try:
                if tname == "openbooks_search":
                    res = run_search(args["query"], args.get("source", "auto"), int(args.get("count", 8)), bool(args.get("oa_only", False)))
                elif tname == "openbooks_isbn":
                    res = lookup_isbn(args["isbn"])
                elif tname == "openbooks_meta":
                    res = inspect_local_meta(Path(args["path"]))
                elif tname == "openbooks_shelf_list":
                    res = _load_shelf()
                elif tname == "openbooks_download" and not read_only:
                    res = download_legal(args["id"], DEFAULT_BOOKS_DIR, args.get("format", "auto"))
                elif tname == "openbooks_shelf_note" and not read_only:
                    shelf = _load_shelf()
                    found = False
                    for it in shelf.get("items", []):
                        if it.get("id") == args["id"]:
                            it["note"] = args["note"]
                            found = True
                    if not found:
                        raise ValueError(f"Shelf item not found: {args['id']}")
                    _save_shelf(shelf)
                    res = {"ok": True, "id": args["id"], "note": args["note"]}
                else:
                    raise ValueError(f"Unknown or disabled tool: {tname}")
                _send({
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]},
                })
            except Exception as e:
                _send({
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {"isError": True, "content": [{"type": "text", "text": str(e)}]},
                })
        elif rid is not None:
            _send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Method not found: {method}"}})


# ---------------------------------------------------------------------------
# CLI Formatting & Entrypoint
# ---------------------------------------------------------------------------

def _print_search_table(rows: list[dict]) -> None:
    if not rows:
        print("No matching legal/open results found.")
        return
    for i, r in enumerate(rows, 1):
        oa_tag = "[OA可]" if r.get("oa_downloadable") else "[書誌]"
        authors = ", ".join(r.get("authors") or []) or "Unknown"
        yr = r.get("year") or "-"
        title = r["title"]
        if len(title) > 100:
            title = title[:97] + "..."
        print(f"{i:>2}. {oa_tag} [{r['id']}] {title} ({yr}) — {authors}")
        if r.get("url"):
            print(f"    URL: {r['url']}")


def main() -> None:
    parser = argparse.ArgumentParser(prog="openbooks", description="Legal & Free Open-Access Book/Paper CLI & MCP Server")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_doc = sub.add_parser("doctor", help="Check connectivity to all 9 legal primary sources")
    p_doc.add_argument("--json", action="store_true")

    p_s = sub.add_parser("search", help="Search legal books and scholarly works")
    p_s.add_argument("query")
    p_s.add_argument("--source", default="auto", choices=["auto", "openlibrary", "archive", "aozora", "cinii", "openalex", "arxiv", "jstage", "crossref"])
    p_s.add_argument("--oa-only", action="store_true", help="Only return legally downloadable OA/PD items")
    p_s.add_argument("--type", default="all", choices=["all", "book", "paper"])
    p_s.add_argument("--count", type=int, default=8)
    p_s.add_argument("--json", action="store_true")

    p_i = sub.add_parser("isbn", help="Look up ISBN metadata via openBD + OpenLibrary + Crossref")
    p_i.add_argument("isbn")
    p_i.add_argument("--json", action="store_true")

    p_d = sub.add_parser("download", help="Download a permitted OA/PD item (aozora:, archive:, arxiv:, openalex:)")
    p_d.add_argument("target_id")
    p_d.add_argument("--dir", default=str(DEFAULT_BOOKS_DIR))
    p_d.add_argument("--format", default="auto", choices=["auto", "epub", "pdf", "txt"])
    p_d.add_argument("--no-clean", action="store_true", help="Skip generating ruby-stripped _clean.txt for Aozora")
    p_d.add_argument("--json", action="store_true")

    p_m = sub.add_parser("meta", help="Inspect or edit local EPUB/PDF metadata offline")
    p_m.add_argument("file")
    p_m.add_argument("-t", "--title")
    p_m.add_argument("-a", "--authors", help="Separate multiple authors with '&'")
    p_m.add_argument("-l", "--language")
    p_m.add_argument("--isbn")
    p_m.add_argument("--json", action="store_true")

    p_sh = sub.add_parser("shelf", help="Manage local downloaded books & notes")
    sh_sub = p_sh.add_subparsers(dest="shelf_cmd", required=True)
    sh_list = sh_sub.add_parser("list")
    sh_list.add_argument("--json", action="store_true")
    sh_note = sh_sub.add_parser("note")
    sh_note.add_argument("id")
    sh_note.add_argument("text")
    sh_exp = sh_sub.add_parser("export-md")
    sh_exp.add_argument("--out", default="")

    p_mcp = sub.add_parser("mcp", help="Run JSON-RPC 2.0 stdio MCP server")
    p_mcp.add_argument("--read-only", action="store_true")

    args = parser.parse_args()

    if args.cmd == "doctor":
        res = run_doctor()
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            for r in res:
                mark = "OK" if r["ok"] else "NG"
                detail = f"HTTP {r.get('status')}" if r["ok"] else r.get("error", "")
                print(f"[{mark}] {r['source']:<16} {detail}")
    elif args.cmd == "search":
        res = run_search(args.query, args.source, args.count, args.oa_only, args.type)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            _print_search_table(res)
    elif args.cmd == "isbn":
        res = lookup_isbn(args.isbn)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            m = res["merged"]
            print(f"ISBN:      {m['isbn']}")
            print(f"Title:     {m['title']}")
            print(f"Authors:   {', '.join(m['authors'])}")
            print(f"Publisher: {m['publisher']} ({m['pubdate']})")
            if m["cover"]:
                print(f"Cover:     {m['cover']}")
            if m["description"]:
                print(f"Summary:   {m['description'][:240]}")
            if m["toc"]:
                print(f"TOC:\n{m['toc'][:400]}")
    elif args.cmd == "download":
        try:
            res = download_legal(args.target_id, Path(args.dir), args.format, not args.no_clean)
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"Downloaded [{res['id']}] {res['title']} ({res['license']})")
            for f in res["files"]:
                print(f"  -> {f}")
    elif args.cmd == "meta":
        p = Path(args.file)
        if any(x is not None for x in (args.title, args.authors, args.language, args.isbn)):
            res = update_epub_meta(p, args.title, args.authors, args.language, args.isbn)
        else:
            res = inspect_local_meta(p)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            for k, v in res.items():
                print(f"{k}: {v}")
    elif args.cmd == "shelf":
        shelf = _load_shelf()
        if args.shelf_cmd == "list":
            if args.json:
                print(json.dumps(shelf, ensure_ascii=False, indent=2))
            else:
                for it in shelf.get("items", []):
                    print(f"[{it['id']}] {it['title']} ({it.get('license', '')})")
                    for f in it.get("files", []):
                        print(f"   file: {f}")
                    if it.get("note"):
                        print(f"   note: {it['note']}")
        elif args.shelf_cmd == "note":
            found = False
            for it in shelf.get("items", []):
                if it.get("id") == args.id:
                    it["note"] = args.text
                    found = True
            if not found:
                print(f"Item not found: {args.id}", file=sys.stderr)
                sys.exit(1)
            _save_shelf(shelf)
            print(f"Updated note for {args.id}")
        elif args.shelf_cmd == "export-md":
            lines = ["# OpenBooks Library Index", ""]
            for it in shelf.get("items", []):
                authors = ", ".join(it.get("authors") or [])
                lines.append(f"- **{it['title']}** ({authors}) `{it['id']}` — {it.get('license', '')}")
                for f in it.get("files", []):
                    lines.append(f"  - File: `{f}`")
                if it.get("note"):
                    lines.append(f"  - Note: {it['note']}")
            md = "\n".join(lines) + "\n"
            if args.out:
                Path(args.out).write_text(md, encoding="utf-8")
                print(f"Exported to {args.out}")
            else:
                print(md)
    elif args.cmd == "mcp":
        run_mcp_server(read_only=args.read_only)


if __name__ == "__main__":
    main()
