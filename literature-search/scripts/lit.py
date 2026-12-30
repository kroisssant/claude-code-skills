#!/usr/bin/env python3
"""Build, read and check a citation graph of research papers.

Standard library only. `pdftotext` is used when present, never required.
Run `python3 lit.py --help`, or `python3 lit.py <command> --help`.

Everything lives in one folder:
  graph.json      the source of truth: papers, citation links, and every query sent out
  graph.html      the graph for a human (made by `export`)
  papers.csv, graph.graphml   the same data for a spreadsheet or Gephi (made by `export`)
  papers/pdf, papers/text     free full texts (made by `fetch`)
  batches/, notes/            work handed to reader agents, and what they return
"""
import argparse
import csv
import datetime
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

S2 = "https://api.semanticscholar.org/graph/v1/paper/"
S2_FIELDS = ("title,abstract,year,venue,publicationTypes,citationCount,externalIds,"
             "openAccessPdf,authors,journal")
CROSSREF = "https://api.crossref.org/works"
EPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
OPENCITATIONS = "https://api.opencitations.net/index/v2/"
PMC_BUCKET = "https://pmc-oa-opendata.s3.amazonaws.com/"

PREPRINT_VENUE = re.compile(r"arxiv|biorxiv|medrxiv|psyarxiv|osf preprints|ssrn|research square|"
                            r"preprints?\.org|techrxiv|chemrxiv|edarxiv|socarxiv", re.I)
PREPRINT_DOI = re.compile(r"^10\.(48550|31234|2139|21203|20944|36227|31219|35542|26434|31235)/")
REVIEW_TITLE = re.compile(r"systematic review|meta-?\s?analy|literature review|scoping review|"
                          r"umbrella review|a review\b|: review\b|review of (the )?(literature|research|evidence|studies)", re.I)
REVIEWED_TYPES = {"journal-article", "proceedings-article"}
BROWSER = "may open in a browser: "  # a free copy is listed, but the site refused the script
RELEVANCE = {0: "off topic", 1: "tangent", 2: "useful", 3: "key"}
READ_ORDER = ["none", "abstract", "full"]


# ---------------------------------------------------------------- network

class Polite:
    """One request at a time per site, with a pause, and give up on sites that refuse us."""
    PAUSE = {"api.semanticscholar.org": 1.1, "arxiv.org": 3.0, "api.crossref.org": 0.2}

    def __init__(self):
        self.guard = threading.Lock()
        self.sites = {}
        self.refusals = Counter()

    def get(self, url, data=None, limit=60_000_000, tries=5, headers=None):
        site = urllib.parse.urlparse(url).netloc.removeprefix("www.")
        with self.guard:
            lock = self.sites.setdefault(site, threading.Lock())
        head = {"User-Agent": "literature-search-skill/1.0", **(headers or {})}
        if data is not None:
            data = json.dumps(data).encode()
            head["Content-Type"] = "application/json"
        if site == "api.semanticscholar.org" and os.environ.get("S2_API_KEY"):
            head["x-api-key"] = os.environ["S2_API_KEY"]
        for attempt in range(tries):
            with lock:
                time.sleep(self.PAUSE.get(site, 0.1))
                try:
                    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=head), timeout=30) as r:
                        return r.read(limit)
                except urllib.error.HTTPError as e:
                    if e.code not in (429, 500, 502, 503, 504) or attempt == tries - 1:
                        raise
                except (urllib.error.URLError, TimeoutError, ConnectionError):
                    if attempt == tries - 1:
                        raise
            time.sleep(2 ** (attempt + 1))

    def json(self, url, data=None):
        return json.loads(self.get(url, data))


NET = Polite()


def quote(text):
    return urllib.parse.quote(text, safe="")


def warn(message):
    print("! " + message, file=sys.stderr)


# ---------------------------------------------------------------- the graph file

def clean_doi(text):
    m = re.search(r"10\.\d{4,9}/[^\s\"<>]+", urllib.parse.unquote(text or ""))
    return m[0].rstrip(".,;").lower() if m else ""


def make_ids(doi="", pmid="", pmcid="", arxiv="", s2=""):
    doi = clean_doi(doi)
    m = re.match(r"10\.48550/arxiv\.(.+)", doi)
    if m and not arxiv:
        arxiv = m[1]
    out = {"doi": doi, "arxiv": re.sub(r"v\d+$", "", str(arxiv or "")), "pmid": str(pmid or ""),
           "pmcid": "PMC" + re.sub(r"\D", "", str(pmcid)) if pmcid else "", "s2": s2 or ""}
    return {k: v for k, v in out.items() if v}


def parse_id(text):
    """Accept a DOI, a link, arxiv:1234.5678, pmid:123, PMC123 or s2:hash."""
    text = text.strip()
    if clean_doi(text):
        return make_ids(doi=text)
    m = re.search(r"arxiv(?:\.org/(?:abs|pdf)/|:)([\w.\-/]+?)(?:\.pdf)?$", text, re.I)
    if m:
        return make_ids(arxiv=m[1])
    m = re.search(r"PMC(\d+)", text, re.I)
    if m:
        return make_ids(pmcid=m[1])
    m = re.search(r"(?:pmid:|pubmed\.ncbi\.nlm\.nih\.gov/)(\d+)", text, re.I)
    if m:
        return make_ids(pmid=m[1])
    m = re.fullmatch(r"s2:([0-9a-f]{40})", text)
    if m:
        return make_ids(s2=m[1])
    return {}


def s2_name(ids):
    """The name Semantic Scholar knows a paper by."""
    return next((f"{n}:{ids[k].removeprefix('PMC')}" for k, n in (("doi", "DOI"), ("arxiv", "ARXIV"), ("pmid", "PMID"), ("pmcid", "PMCID"))
                 if ids.get(k)), ids.get("s2"))


def main_id(ids):
    for kind in ("doi", "arxiv", "pmid", "pmcid", "s2"):
        if ids.get(kind):
            return ids[kind] if kind in ("doi", "pmcid") else f"{kind}:{ids[kind]}"
    return ""


class Graph:
    def __init__(self, folder, data):
        self.folder, self.data = Path(folder), data
        self.papers = data["papers"]
        self.links = {tuple(x) for x in data["links"]}
        self.index = {f"{k}:{v}": key for key, p in self.papers.items() for ids in [*p.get("also", []), p["ids"]] for k, v in ids.items()}

    def find(self, ids):
        for k, v in ids.items():
            if f"{k}:{v}" in self.index:
                return self.index[f"{k}:{v}"]
        return None

    def lookup(self, text):
        return text if text in self.papers else self.find(parse_id(text))

    def put(self, ids, via=None, **info):
        """Add a paper or merge into the one we have. Returns its key, or None without any id."""
        if not ids:
            return None
        key = self.find(ids)
        if key is None:
            key = main_id(ids)
            self.papers[key] = {"ids": {}, "title": "", "authors": [], "year": None, "venue": "", "abstract": "",
                                "types": [], "cited_by": None, "free_url": "", "found_via": [], "seed": False,
                                "relevance": None, "why": "", "read": "none", "note": None, "files": {}}
        p = self.papers[key]
        for k, v in ids.items():
            other = self.index.get(f"{k}:{v}")
            if other is None or other == key:
                p["ids"].setdefault(k, v)
                self.index[f"{k}:{v}"] = key
        if via and via not in p["found_via"]:
            p["found_via"].append(via)
        for k, v in info.items():
            if k == "types":
                p["types"] = sorted(set(p["types"]) | set(v or []))
            elif k == "cited_by":
                p["cited_by"] = max(p["cited_by"] or 0, v) if v is not None else p["cited_by"]
            elif k == "abstract":
                if len(v or "") > len(p["abstract"]):
                    p["abstract"] = v
            elif v and not p.get(k):
                p[k] = v
        return key

    def merge(self, old, new):
        """Two records of one paper, such as a preprint and its journal version, become the second one."""
        a, b = self.papers.pop(old), self.papers[new]
        b.setdefault("also", []).extend([a["ids"], *a.get("also", [])])
        for ids in b["also"]:
            for k, v in ids.items():
                b["ids"].setdefault(k, v)
                self.index[f"{k}:{v}"] = new
        b["found_via"] += [v for v in a["found_via"] if v not in b["found_via"] and v.get("from") != new]
        b["seed"] = b["seed"] or a["seed"]
        if (a["relevance"] if a["relevance"] is not None else -1) > (b["relevance"] if b["relevance"] is not None else -1):
            b["relevance"], b["why"] = a["relevance"], a["why"]
        if len(a["abstract"]) > len(b["abstract"]):
            b["abstract"] = a["abstract"]
        if a["files"] and not b["files"]:
            b["files"], b["files_from"] = a["files"], f"{old}, an earlier version"
        if a["note"] and READ_ORDER.index(a["read"]) > READ_ORDER.index(b["read"]):
            b["note"], b["read"] = a["note"], a["read"]
        self.links = {(new if x == old else x, new if y == old else y) for x, y in self.links}
        self.links.discard((new, new))

    def merge_versions(self):
        """Merge an unreviewed version into the published one: linked by Crossref, or same title and a shared author."""
        def surnames(p):
            return {plain(n.split()[-1]) for n in p["authors"] if n.split()}

        by_title, merged = {}, 0
        for key, p in self.papers.items():
            if len(plain(p["title"])) >= 25 and evidence(p)[0] in ("study", "review"):
                by_title.setdefault(plain(p["title"]), key)
        for key in list(self.papers):
            p = self.papers[key]
            if evidence(p)[0] != "lead" or p.get("crossref_type") not in (None, "posted-content"):
                continue  # a book and a review of that book share a title
            new = self.find({"doi": p["published_as"]}) if p.get("published_as") else None
            if not new or new == key:
                new = by_title.get(plain(p["title"]))
                if not new or not surnames(p) & surnames(self.papers[new]) or abs((p["year"] or 0) - (self.papers[new]["year"] or 0)) > 4:
                    continue
            if self.papers[new]["title"]:
                self.merge(key, new)
                merged += 1
        return merged

    def core(self):
        return {k for k, p in self.papers.items() if p["seed"] or (p["relevance"] or 0) >= 2}

    def save(self):
        self.data["links"] = sorted(self.links)
        tmp = self.folder / "graph.json.tmp"
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.folder / "graph.json")


def load(folder):
    path = Path(folder) / "graph.json"
    if not path.exists():
        sys.exit(f"No graph.json in {folder}. Run `init` first.")
    return Graph(folder, json.loads(path.read_text(encoding="utf-8")))


@contextmanager
def editing(folder, command, **details):
    """Lock, load, change, save. Several agents can add papers at the same time."""
    lock, start = Path(folder) / "graph.lock", time.time()
    while True:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL))
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > 120:
                    lock.unlink()
                    continue
            except FileNotFoundError:
                continue
            if time.time() - start > 180:
                sys.exit("graph.json stayed locked for 3 minutes")
            time.sleep(0.1)
    try:
        g = load(folder)
        yield g
        g.data["log"].append({"when": datetime.datetime.now().isoformat(timespec="seconds"), "did": command, **details})
        g.save()
    finally:
        lock.unlink(missing_ok=True)


# ---------------------------------------------------------------- reading what the databases return

def from_s2(x):
    e, journal = x.get("externalIds") or {}, x.get("journal") or {}
    ids = make_ids(e.get("DOI"), e.get("PubMed"), e.get("PubMedCentral"), e.get("ArXiv"), x.get("paperId"))
    # Semantic Scholar calls many plain studies "Review", so keep that apart from PubMed's label
    types = ["PossibleReview" if t == "Review" else t for t in x.get("publicationTypes") or []]
    return ids, dict(title=x.get("title"), abstract=x.get("abstract"), year=x.get("year"),
                     venue=x.get("venue") or journal.get("name"), types=types,
                     cited_by=x.get("citationCount"), free_url=(x.get("openAccessPdf") or {}).get("url"),
                     authors=[a["name"] for a in x.get("authors") or [] if a.get("name")][:12])


def from_epmc(x):
    ids = make_ids(x.get("doi"), x.get("pmid"), x.get("pmcid"))
    types = (x.get("pubTypeList") or {}).get("pubType") or []
    names = ["Preprint"] if x.get("source") == "PPR" else []
    low = " ".join(types).lower()
    names += [n for n, word in (("Review", "review"), ("MetaAnalysis", "meta-analysis"), ("Retracted", "retracted")) if word in low]
    return ids, dict(title=re.sub(r"<[^>]+>", "", x.get("title") or "").rstrip("."), abstract=re.sub(r"<[^>]+>", " ", x.get("abstractText") or ""),
                     year=int(x["pubYear"]) if str(x.get("pubYear", "")).isdigit() else None,
                     venue=((x.get("journalInfo") or {}).get("journal") or {}).get("title"), types=names,
                     cited_by=x.get("citedByCount"),
                     # "Patil S" becomes "S Patil", so the surname is last as in the other databases
                     authors=[re.sub(r"^(.+) ([A-Z]{1,3})$", r"\2 \1", a.strip(" .")) for a in (x.get("authorString") or "").split(",") if a.strip(" .")][:12])


def from_crossref(x):
    year = ((x.get("issued") or {}).get("date-parts") or [[None]])[0][0]
    info = dict(title=" ".join((x.get("title") or [""])[0].split()), year=year, venue=(x.get("container-title") or [""])[0],
                cited_by=x.get("is-referenced-by-count"), crossref_type=x.get("type"),
                abstract=re.sub(r"<[^>]+>", " ", x.get("abstract") or ""),
                authors=[" ".join(filter(None, (a.get("given"), a.get("family")))) for a in x.get("author") or []][:12])
    notices = {u.get("type") for u in x.get("updated-by") or []}
    if notices & {"retraction", "withdrawal", "removal"}:
        info["types"] = ["Retracted"]
    elif notices & {"expression_of_concern", "expression-of-concern"}:
        info["types"] = ["Concern"]
    published = [r["id"] for r in (x.get("relation") or {}).get("is-preprint-of") or [] if r.get("id-type") == "doi"]
    if published:
        info["published_as"] = clean_doi(published[0])
    return make_ids(x.get("DOI")), info


def evidence(p):
    """What kind of source this is, and why. 'lead' means: follow it, do not lean on it."""
    types, title, doi = set(p["types"]), p["title"] or "", p["ids"].get("doi", "")
    kind = p.get("crossref_type")
    if "Retracted" in types or re.match(r"\W*(retracted|withdrawn)\b", title, re.I):
        return "retracted", "retracted or withdrawn"
    preprint = (kind == "posted-content" or "Preprint" in types or PREPRINT_VENUE.search(p["venue"] or "")
                or (PREPRINT_DOI.match(doi) and not p["venue"]))
    if preprint and kind not in REVIEWED_TYPES:
        later = p.get("published_as")
        return "lead", "preprint" + (f"; published version: {later}" if later else ", no published version recorded")
    reviewed = kind in REVIEWED_TYPES or (kind is None and p["venue"] and types & {"JournalArticle", "Conference", "Review", "PossibleReview", "MetaAnalysis"}) \
        or (kind is None and p["venue"] and p["ids"].get("pmid"))
    if not reviewed:
        return "lead", {"dissertation": "thesis", "report": "report", "book-chapter": "book chapter", "book": "book",
                        "monograph": "book"}.get(kind, "no journal or conference recorded")
    caution = "; the journal published an expression of concern" if "Concern" in types else ""
    said = (p.get("note") or {}).get("paper_type")  # whoever read the paper knows best
    if said == "review" or (said != "study" and (types & {"Review", "MetaAnalysis"} or REVIEW_TITLE.search(title))):
        return "review", "review or meta-analysis in a journal" + caution
    return "study", ("journal or conference paper" + ("; may be a review" if "PossibleReview" in types and not said else "") + caution)


# ---------------------------------------------------------------- commands

def cmd_init(a):
    folder = Path(a.folder)
    if (folder / "graph.json").exists():
        sys.exit(f"{folder}/graph.json already exists. Keep using it, or choose another folder.")
    folder.mkdir(parents=True, exist_ok=True)
    Graph(folder, {"question": a.question, "terms": [t.strip().lower() for t in a.terms.split(";") if t.strip()],
                   "created": datetime.date.today().isoformat(), "papers": {}, "links": [], "log": []}).save()
    print(f"Created {folder}/graph.json")


def search_s2(query, reviews, limit):
    kinds = "&publicationTypes=Review,MetaAnalysis" if reviews else ""
    url = f"{S2}search/bulk?query={quote(query)}{kinds}&sort=citationCount:desc&fields={S2_FIELDS}"
    return [from_s2(x) for x in (NET.json(url).get("data") or [])[:limit]]


def search_epmc(query, reviews, limit):
    if reviews:
        query = f'({query}) AND (PUB_TYPE:"review" OR PUB_TYPE:"systematic-review" OR PUB_TYPE:"meta-analysis")'
    url = f"{EPMC}?query={quote(query)}&format=json&resultType=core&pageSize={min(limit, 100)}"
    return [from_epmc(x) for x in NET.json(url)["resultList"]["result"]]


def search_crossref(query, reviews, limit):
    query += " review meta-analysis" if reviews else ""
    url = f"{CROSSREF}?query.bibliographic={quote(query)}&rows={min(limit, 100)}"
    return [from_crossref(x) for x in NET.json(url)["message"]["items"]]


def cmd_search(a):
    sources = {"s2": search_s2, "epmc": search_epmc, "crossref": search_crossref}
    use = a.source or list(sources)
    found = []
    with ThreadPoolExecutor(3) as pool:
        jobs = {name: pool.submit(sources[name], a.query, a.reviews, a.limit) for name in use}
    for name, job in jobs.items():
        try:
            got = job.result()
            print(f"{name}: {len(got)}")
            found += [(name, ids, info) for ids, info in got if ids and info.get("title")]
        except Exception as e:
            warn(f"{name} failed ({e}); its results are missing from this search")
    with editing(a.folder, "search", query=a.query, reviews=a.reviews, sources=use) as g:
        before = len(g.papers)
        keys = list(dict.fromkeys(g.put(ids, {"how": "search", "query": a.query}, **info) for _, ids, info in found))
        new = len(g.papers) - before
        show(g, sorted(keys, key=lambda k: -score(g, k, g.core()))[:a.show])
    print(f"\n{len(keys)} papers, {new} new")


def epmc_records(ids_list):
    """Europe PMC's record for each paper that has a DOI, PubMed or PMC id."""
    parts = []
    for ids in ids_list:
        if ids.get("doi") and not re.search(r'["\\]', ids["doi"]):
            parts.append(f'DOI:"{ids["doi"]}"')
        elif ids.get("pmid"):
            parts.append(f'(EXT_ID:{ids["pmid"]} AND SRC:MED)')
        elif ids.get("pmcid"):
            parts.append(f'PMCID:{ids["pmcid"]}')
    out = []
    for i in range(0, len(parts), 20):
        try:
            url = f"{EPMC}?query={quote(' OR '.join(parts[i:i + 20]))}&format=json&resultType=core&pageSize=60"
            out += [from_epmc(x) for x in NET.json(url)["resultList"]["result"]]
        except Exception as e:
            warn(f"Europe PMC details failed for {len(parts[i:i + 20])} papers ({e})")
    return out


def cmd_add(a):
    short = {t: ids for t in a.ids for ids in [parse_id(t)] if ids and not ids.get("doi") and (ids.get("pmid") or ids.get("pmcid"))}
    known = epmc_records(short.values()) if short else []
    with editing(a.folder, "add", ids=a.ids, seed=a.seed) as g:
        for text in a.ids:
            ids = parse_id(text)
            if text in short:  # most databases need the DOI
                ids = next((full for full, _ in known if set(ids.items()) & set(full.items())), ids)
            key = g.lookup(text) or g.put(ids, {"how": "hand"})
            if not key:
                warn(f"not a DOI, arXiv, PubMed or PMC id: {text}")
                continue
            if a.seed:
                g.papers[key]["seed"] = True
                g.papers[key]["relevance"] = max(g.papers[key]["relevance"] or 0, 2)
                g.papers[key]["why"] = g.papers[key]["why"] or a.why or "starting paper"
            print(("seed " if a.seed else "added ") + key)
    enrich(a.folder, only_missing=True)


def neighbours(key, ids, direction, most):
    """Papers this one cites, or that cite it. Two sources, because each has gaps."""
    out, notes = [], []
    s2id = s2_name(ids)
    what, field = ("references", "citedPaper") if direction == "back" else ("citations", "citingPaper")
    offset = 0
    try:
        while offset is not None and offset < most:
            page = NET.json(f"{S2}{urllib.parse.quote(s2id, safe=':/')}/{what}?offset={offset}&limit={min(500, most - offset)}"
                            f"&fields=title,year,externalIds,citationCount,venue,publicationTypes")
            out += [from_s2(x[field]) for x in page.get("data") or [] if x.get(field)]
            offset = page.get("next")
        if offset is not None:
            notes.append(f"{key}: stopped at {most} {what}; there are more")
    except Exception as e:
        notes.append(f"{key}: Semantic Scholar {what} failed ({e})")
    if ids.get("doi"):
        try:
            rows = NET.json(f"{OPENCITATIONS}{what}/doi:{quote(ids['doi'])}")
            side = "cited" if direction == "back" else "citing"
            if len(rows) > most:
                notes.append(f"{key}: OpenCitations lists {len(rows)} {what}, kept {most}")
            for row in rows[:most]:
                parts = dict(p.split(":", 1) for p in row[side].split() if ":" in p)
                new = make_ids(parts.get("doi"), parts.get("pmid"))
                if new:
                    out.append((new, {}))
        except Exception as e:
            notes.append(f"{key}: OpenCitations {what} failed ({e})")
    return key, direction, out, notes


def cmd_expand(a):
    g = load(a.folder)
    done = {(x["id"], d) for x in g.data["log"] if x["did"] == "expand" for d in x["directions"]}
    wanted = [g.lookup(x) for x in a.ids] if a.ids else sorted(g.core(), key=lambda k: -score(g, k, g.core()))
    ways = ["back", "forward"] if a.direction == "both" else [a.direction]
    jobs = [(k, d) for k in wanted if k for d in ways if (k, d) not in done][:a.papers * len(ways)]
    if not jobs:
        print("Nothing left to expand. Judge more papers, or add seeds.")
        return
    before = len(g.papers)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda j: neighbours(j[0], g.papers[j[0]]["ids"], j[1], a.max), jobs))
    for key in dict.fromkeys(k for k, _ in jobs):
        mine = [r for r in results if r[0] == key]
        with editing(a.folder, "expand", id=key, directions=[r[1] for r in mine if r[2]], found=sum(len(r[2]) for r in mine)) as g:
            for _, direction, found, notes in mine:
                for ids, info in found:
                    how = "cited by" if direction == "back" else "cites"
                    other = g.put(ids, {"how": how, "from": key}, **info)
                    if other and other != key:
                        g.links.add((key, other) if direction == "back" else (other, key))
        for r in mine:
            for n in r[3]:
                warn(n)
            print(f"{'cites' if r[1] == 'back' else 'cited by'} {len(r[2]):5}  {key}  {g.papers[key]['title'][:70]}")
    print(f"\n{len(g.papers)} papers in the graph, {len(g.papers) - before} new")
    enrich(a.folder, only_missing=True, top=a.enrich)


def enrich(folder, only_missing=True, top=None):
    """Fill in titles, abstracts, journals and retractions."""
    g = load(folder)
    core = g.core()
    todo = [k for k, p in g.papers.items() if not (only_missing and p.get("checked"))]
    todo.sort(key=lambda k: (k not in core, -score(g, k, core)))
    left = len(todo) - (top or len(todo))
    todo = todo[:top] if top else todo
    if not todo:
        return
    s2rows, crossrows, s2ok, crossok = [], [], set(), set()

    def s2_batch(keys):
        names = []
        for k in keys:
            ids = g.papers[k]["ids"]
            names.append(ids.get("s2") or s2_name(ids))
        return keys, NET.json(f"{S2}batch?fields={S2_FIELDS}", {"ids": names})

    def crossref_batch(keys):
        dois = ",".join("doi:" + g.papers[k]["ids"]["doi"] for k in keys)
        return keys, NET.json(f"{CROSSREF}?filter={quote(dois)}&rows={len(keys)}")["message"]["items"]

    def chunks(items, n):
        return [items[i:i + n] for i in range(0, len(items), n)]

    with_doi = [k for k in todo if g.papers[k]["ids"].get("doi") and "," not in g.papers[k]["ids"]["doi"]]
    with ThreadPoolExecutor(4) as pool:
        first = [pool.submit(s2_batch, c) for c in chunks(todo, 250)]
        second = [pool.submit(crossref_batch, c) for c in chunks(with_doi, 40)]
    for jobs, rows, ok, name in ((first, s2rows, s2ok, "Semantic Scholar"), (second, crossrows, crossok, "Crossref")):
        for job in jobs:
            try:
                keys, got = job.result()
                rows += zip(keys, got) if name == "Semantic Scholar" else [(None, x) for x in got]
                ok.update(keys)
            except Exception as e:
                warn(f"{name} details failed for one batch ({e}); run `enrich` again later")
    has_text = {k for (k, x) in s2rows if x and x.get("abstract")} | {g.find(from_crossref(x)[0]) for _, x in crossrows if x.get("abstract")}
    blank = [k for k in todo if not g.papers[k]["abstract"] and k not in has_text and g.papers[k]["ids"].keys() & {"doi", "pmid", "pmcid"}]
    extra = epmc_records([g.papers[k]["ids"] for k in blank[:400]])
    with editing(folder, "enrich", papers=len(todo)) as g:
        # Crossref first: its journal names and publication types are more reliable
        for _, x in crossrows:
            ids, info = from_crossref(x)
            if g.find(ids):
                key = g.put(ids, **info)
                later = info.get("published_as")
                if later and key in g.core() and not g.find({"doi": later}):
                    g.put({"doi": later}, {"how": "published version of", "from": key})
        for key, x in s2rows:
            if x and key in g.papers:
                ids, info = from_s2(x)
                g.put({**ids, **g.papers[key]["ids"]}, **info)
        for ids, info in extra:
            if g.find(ids):
                g.put(ids, **info)
        for k in todo:
            if k in g.papers and k in s2ok and (k in crossok or k not in with_doi):
                g.papers[k]["checked"] = True
        blank = sum(not g.papers[k]["title"] for k in todo if k in g.papers)
        merged = g.merge_versions()
    print(f"Details checked for {len(todo)} papers" + (f"; {blank} have no title in any database" if blank else "")
          + (f"; {merged} preprints merged into their published version" if merged else "")
          + (f"; {left} lower-ranked papers left (run `enrich` for all)" if left > 0 else ""))


def cmd_enrich(a):
    enrich(a.folder, only_missing=not a.again, top=a.top)


_LINKED = {}


def linked(g):
    if _LINKED.get("for") != (id(g), len(g.links)):
        near = {}
        for x, y in g.links:
            near.setdefault(x, set()).add(y)
            near.setdefault(y, set()).add(x)
        _LINKED.update({"for": (id(g), len(g.links)), "near": near})
    return _LINKED["near"]


def term_hits(g, p):
    """How many of the user's terms appear, with the title counting double. Hyphens and a final s don't matter."""
    title, body = (re.sub(r"[-\u2010\u2011]", "", x.lower()) for x in (p["title"], p["abstract"]))
    terms = {re.sub(r"[-\u2010\u2011]", "", t).rstrip("s") for t in g.data["terms"]} - {""}
    return sum(2 if t in title else t in body for t in terms)


def score(g, key, core):
    """Order for judging, not a verdict: matching words, links to useful papers, citations per year."""
    p = g.papers[key]
    links = len(linked(g).get(key, set()) & core)
    hits = term_hits(g, p)
    if g.data["terms"] and not hits:
        links *= 0.25  # everyone cites the statistics and reporting guides, so links alone prove little
    age = max(1, datetime.date.today().year - (p["year"] or 2000) + 1)
    return math.log2(1 + links) + min(hits, 6) + 0.5 * math.log10(1 + (p["cited_by"] or 0) / age) + 0.5 * (evidence(p)[0] == "review")


def show(g, keys):
    for k in keys:
        p = g.papers[k]
        print(f"[{evidence(p)[0]:9}] {p['year'] or '----'}  cited {p['cited_by'] or 0:<6} {k}\n    {p['title'][:150]}")


def pick(g, a):
    keys = [k for k, p in g.papers.items() if p["title"]]
    if a.unjudged:
        keys = [k for k in keys if g.papers[k]["relevance"] is None]
    if a.min_relevance is not None:
        keys = [k for k in keys if (g.papers[k]["relevance"] or 0) >= a.min_relevance]
    if a.kind:
        keys = [k for k in keys if evidence(g.papers[k])[0] == a.kind]
    core = g.core()
    return sorted(keys, key=lambda k: -score(g, k, core))[:a.top]


def cmd_list(a):
    g = load(a.folder)
    keys = pick(g, a)
    if not a.json:
        return show(g, keys)
    core, near = g.core(), linked(g)
    rows = [{"id": k, "title": p["title"], "year": p["year"], "venue": p["venue"], "evidence": evidence(p)[1], "cited_by": p["cited_by"],
             "links_to_useful_papers": len(near.get(k, set()) & core), "relevance": p["relevance"], "read": p["read"],
             "abstract": p["abstract"][:a.abstract]} for k in keys for p in [g.papers[k]]]
    text = json.dumps(rows, ensure_ascii=False, indent=1)
    if a.json == "-":
        print(text)
    else:
        Path(a.json).write_text(text, encoding="utf-8")
        print(f"{len(rows)} papers written to {a.json}")


def cmd_judge(a):
    rows, count = [], Counter()
    for f in a.files:
        rows += json.loads(Path(f).read_text(encoding="utf-8"))
    with editing(a.folder, "judge", papers=len(rows)) as g:
        for x in rows:
            key = g.lookup(str(x.get("id", "")))
            if not key or x.get("relevance") not in RELEVANCE:
                warn(f"skipped, unknown id or relevance not 0 to 3: {x.get('id')}")
                continue
            g.papers[key]["relevance"], g.papers[key]["why"] = x["relevance"], x.get("why", "")
            count[RELEVANCE[x["relevance"]]] += 1
    print(dict(count))


def file_name(p):
    def tidy(s, n):
        return re.sub(r"[^A-Za-z0-9]+", "-", unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode())[:n].strip("-")
    author = tidy(p["authors"][0].split()[-1], 25) if p["authors"] else ""
    tail = re.sub(r"[^A-Za-z0-9]", "", main_id(p["ids"]))[-8:]
    return f"{p['year'] or 'nd'}_{author or 'unknown'}_{tidy(p['title'], 70)}_{tail}"


def title_matches(title, text):
    words = re.findall(r"[^\W\d_]{4,}", title.lower())
    start = " ".join(text[:15000].lower().split())
    return not words or sum(w in start for w in words) / len(words) >= 0.6


def make_text(pdf, txt):
    if shutil.which("pdftotext"):
        try:
            subprocess.run(["pdftotext", "-q", str(pdf), str(txt)], timeout=60, check=False)
        except subprocess.TimeoutExpired:
            pass
    return txt.exists()


def fetch_one(folder, p):
    base, why = file_name(p), "no free copy found"
    pdf, txt = folder / "papers/pdf" / (base + ".pdf"), folder / "papers/text" / (base + ".txt")
    options = []
    if p["ids"].get("pmcid"):
        try:
            pmc = p["ids"]["pmcid"]
            names = re.findall(r"<Key>([^<]+)</Key>", NET.get(f"{PMC_BUCKET}?list-type=2&max-keys=1000&prefix={pmc}.").decode())
            for ext in ("pdf", "txt"):
                own = [n for n in names if re.fullmatch(rf"{pmc}\.(\d+)/{pmc}\.\1\.{ext}", n)]
                if own:
                    options.append((ext, PMC_BUCKET + max(own, key=lambda n: int(re.search(r"\.(\d+)/", n)[1]))))
        except Exception as e:
            why = str(e)[:80]
    if p["ids"].get("arxiv"):
        options.append(("pdf", "https://arxiv.org/pdf/" + p["ids"]["arxiv"]))
    if (p["free_url"] or "").startswith("http"):
        options.append(("pdf", p["free_url"]))
    files = {}
    for ext, url in options:
        site = urllib.parse.urlparse(url).netloc
        if ext in files:
            continue
        if NET.refusals[site] >= 4:
            why = f"{BROWSER}{url}"
            continue
        try:
            body = NET.get(url, tries=2, headers={"Accept": "application/pdf,text/plain"})
        except Exception as e:
            NET.refusals[site] += 1  # the site says no: respect it, and stop asking after a few
            why = f"{BROWSER}{url}"
            continue
        if ext == "pdf" and not body[:1024].lstrip().startswith(b"%PDF"):
            NET.refusals[site] += 1
            why = f"{BROWSER}{url}"
            continue
        target = pdf if ext == "pdf" else txt
        target.write_bytes(body)
        files[ext] = target
    if "pdf" in files and "txt" not in files and make_text(pdf, txt):
        files["txt"] = txt
    if "txt" in files:
        text = txt.read_text(encoding="utf-8", errors="ignore")
        if len(text.strip()) < 1500:  # a scan without a text layer
            txt.unlink()
            del files["txt"]
        elif not title_matches(p["title"], text):
            for f in files.values():
                f.unlink(missing_ok=True)
            return {}, "the file is a different paper, discarded"
    return {k: str(v.relative_to(folder)) for k, v in files.items()}, "" if files else why


def cmd_fetch(a):
    folder = Path(a.folder)
    for d in ("papers/pdf", "papers/text"):
        (folder / d).mkdir(parents=True, exist_ok=True)
    g = load(folder)
    extra = epmc_records([p["ids"] for p in g.papers.values() if (p["relevance"] or 0) >= 2 and not p["abstract"]])
    if extra:
        with editing(folder, "abstracts", found=len(extra)) as g:
            for ids, info in extra:
                if g.find(ids):
                    g.put(ids, **info)
    core = g.core()
    keys = [k for k, p in g.papers.items() if (p["relevance"] or 0) >= a.min_relevance and not p["files"] and evidence(p)[0] != "retracted"]
    keys = sorted(keys, key=lambda k: -score(g, k, core))[:a.top]
    with ThreadPoolExecutor(6) as pool:
        got = list(pool.map(lambda k: fetch_one(folder, g.papers[k]), keys))
    with editing(folder, "fetch", asked=len(keys), got=sum(bool(f) for f, _ in got)) as g:
        for k, (files, why) in zip(keys, got):
            g.papers[k]["files"] = files
            g.papers[k]["no_file"] = why
    print(f"{sum(bool(f) for f, _ in got)} of {len(keys)} papers downloaded")
    for why, n in Counter(w for _, w in got if w and not w.startswith(BROWSER)).most_common(8):
        print(f"  {n:4}  {why}")
    refused = [(k, w) for k, (_, w) in zip(keys, got) if w.startswith(BROWSER)]
    if refused:
        print(f"  {len(refused):4}  listed as free, but the site refused the script. The user can open them in a browser, then use `attach`:")
        for k, w in refused[:15]:
            print(f"        {k}  {w.removeprefix(BROWSER)}")


def cmd_attach(a):
    """Add a PDF or text file that a person downloaded."""
    folder, source = Path(a.folder), Path(a.file)
    key = load(folder).lookup(a.id)
    if not key:
        sys.exit(f"{a.id} is not in the graph. Run `add` first.")
    for d in ("papers/pdf", "papers/text"):
        (folder / d).mkdir(parents=True, exist_ok=True)
    body = source.read_bytes()
    with editing(folder, "attach", id=key) as g:
        p = g.papers[key]
        pdf, txt = folder / "papers/pdf" / (file_name(p) + ".pdf"), folder / "papers/text" / (file_name(p) + ".txt")
        files = {}
        if body[:1024].lstrip().startswith(b"%PDF"):
            pdf.write_bytes(body)
            files["pdf"] = pdf
            if make_text(pdf, txt):
                files["txt"] = txt
        else:
            txt.write_bytes(body)
            files["txt"] = txt
        if "txt" in files and not a.force and not title_matches(p["title"], txt.read_text(encoding="utf-8", errors="ignore")):
            for f in files.values():
                f.unlink()
            sys.exit(f"Refused: the title of {key} is not in this file. If it really is that paper, repeat with --force.")
        p["files"], p["no_file"] = {k: str(v.relative_to(folder)) for k, v in files.items()}, ""
    print(f"Attached to {key}: {', '.join(files)}")


def cmd_queue(a):
    """Split unread papers into batches. Haiku gets the short, plain ones."""
    folder = Path(a.folder)
    g = load(folder)
    core = g.core()
    groups, nothing = {"haiku": [], "sonnet": []}, []
    for k in sorted(core, key=lambda k: (-(g.papers[k]["relevance"] or 0), -score(g, k, core))):
        p, kind = g.papers[k], evidence(g.papers[k])[0]
        text, pdf = p["files"].get("txt"), p["files"].get("pdf")
        have = "full" if text or pdf else "abstract" if p["abstract"] else "none"
        if have == "none" and kind != "retracted":
            nothing.append(k)
        again = a.retry and p["note"] and (not p["note"].get("confident", True) or p["note"].get("quote_found") is False)
        if have == "none" or kind == "retracted" or (READ_ORDER.index(p["read"]) >= READ_ORDER.index(have) and not again):
            continue
        size = (folder / text).stat().st_size if text else 0
        hard = again or (have == "full" and (p["relevance"] == 3 or kind != "study" or size > 90_000 or not text))
        groups["sonnet" if hard else "haiku"].append({
            "id": k, "title": p["title"], "year": p["year"], "venue": p["venue"], "source_type": evidence(p)[1], "have": have,
            "text_file": str((folder / text).resolve()) if text else None, "pdf_file": str((folder / pdf).resolve()) if pdf else None,
            "abstract": p["abstract"]})
    (folder / "batches").mkdir(exist_ok=True)
    (folder / "notes").mkdir(exist_ok=True)
    for old in (folder / "batches").glob("*.json"):
        old.unlink()
    stamp = datetime.datetime.now().strftime("%H%M%S")
    for model, rows in groups.items():
        full, short = [r for r in rows if r["have"] == "full"], [r for r in rows if r["have"] == "abstract"]
        parts = [full[i:i + a.size] for i in range(0, len(full), a.size)] + [short[i:i + 25] for i in range(0, len(short), 25)]
        for n, part in enumerate(parts, 1):
            name = f"{model}-{stamp}-{n:02}.json"
            (folder / "batches" / name).write_text(json.dumps(
                {"question": g.data["question"], "write_notes_to": str((folder / "notes" / name).resolve()), "papers": part}, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"{model:7} {len(part):3} papers ({part[0]['have']})  {(folder / 'batches' / name).resolve()}")
    if not any(groups.values()):
        print("Nothing left to read.")
    if nothing:
        print(f"\nNOT in any batch, because there is no abstract and no text ({len(nothing)}). List the important ones in the report as unread:")
        for k in nothing:
            p = g.papers[k]
            print(f"  {RELEVANCE.get(p['relevance'], '')}: {k}  {p['title'][:80]}  {p.get('no_file') or ''}")


def plain(text):
    text = unicodedata.normalize("NFKC", text).replace("\u00ad", "")
    return re.sub(r"[\W_]+", "", text.lower())


SMALL = {w: n for n, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
                                    "fifteen sixteen seventeen eighteen nineteen".split())}
SMALL.update({w: 10 * n for n, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)})


def spelled_numbers(text):
    """'One hundred and fifteen students' gives 115, and also 1 and 15."""
    found, total, last = set(), 0, None
    for w in re.findall(r"[a-z]+|[^a-z\s-]", text.lower()) + ["."]:
        if w in SMALL:
            n = SMALL[w]
            joins = last == "hundred" or (last == "tens" and 0 < n < 10)
            total = total + n if joins else n
            last = "tens" if n >= 20 else "unit"
            found |= {str(n), str(total)}
        elif w == "hundred" and last:
            total, last = total * 100, "hundred"
            found.add(str(total))
        elif not (w == "and" and last == "hundred"):
            last = None
    return found


def missing_numbers(finding, source):
    """Numbers in a summary that its paper doesn't contain. Catches slips and inventions, not misreadings."""
    def tidy(text):
        text = unicodedata.normalize("NFKC", text).replace("\u00b7", ".").replace("\u2212", "-")
        return re.sub(r"(?<=\d)[,\u2009\u202f ](?=\d{3}\b)", "", text)

    have = {x.lstrip("0") for x in re.findall(r"\d*\.?\d+", tidy(source))}
    have |= spelled_numbers(source)
    return [x for x in dict.fromkeys(re.findall(r"\d*\.?\d+", tidy(finding))) if x.lstrip("0") not in have and x.lstrip("0")]


def cmd_notes(a):
    folder, count = Path(a.folder), Counter()
    files = [Path(f) for f in a.files] or sorted((folder / "notes").glob("*.json"))
    rows, differ = [], []
    for f in files:
        try:
            rows += json.loads(f.read_text(encoding="utf-8"))
        except (ValueError, OSError) as e:
            warn(f"{f} could not be read ({e}); ask its reader to write valid JSON")
    with editing(folder, "notes", papers=len(rows)) as g:
        for x in rows:
            key = g.lookup(str(x.get("id", "")))
            if not key:
                warn(f"skipped, unknown id: {x.get('id')}")
                continue
            p = g.papers[key]
            level = x.get("read") if x.get("read") in READ_ORDER else "abstract"
            if level == "full" and not p["files"]:
                level = "abstract"
            source = p["abstract"]
            if p["files"].get("txt"):
                source += " " + (folder / p["files"]["txt"]).read_text(encoding="utf-8", errors="ignore")
            said = plain(x.get("quote") or "")
            checkable = level == "abstract" or "txt" in p["files"]
            x["quote_found"] = (len(said) >= 20 and said in plain(source)) if checkable else None
            wrong = missing_numbers(f"{x.get('finding', '')} {x.get('sample', '')}", f"{p['title']} {source}") if checkable else []
            x["numbers_missing"] = wrong
            if p["note"] and READ_ORDER.index(p["read"]) > READ_ORDER.index(level):
                continue
            p["note"], p["read"] = {k: v for k, v in x.items() if k not in ("id", "read")}, level
            if p["relevance"] is None and x.get("relevance") in RELEVANCE:
                p["relevance"] = x["relevance"]
            elif x.get("relevance") in RELEVANCE and x["relevance"] != p["relevance"]:
                differ.append(f"  {key}: judged {p['relevance']}, reader says {x['relevance']}")
            count["read " + level] += 1
            if x["quote_found"] is False:
                count["quote NOT found in the paper"] += 1
                warn(f"quote not found in the paper: {key}")
            if wrong:
                count["has numbers to look at"] += 1
                warn(f"look at {key}: {', '.join(wrong)} not found in the paper. Calculated, from another paper, or wrong?")
            if not x.get("confident", True):
                count["reader was unsure"] += 1
            for lead in x.get("follow") or []:
                other = g.put(parse_id(str(lead)), {"how": "cited by", "from": key})
                if other and other != key:
                    g.links.add((key, other))
                    count["new papers to follow"] += 1
    print(dict(count))
    if differ:
        print("Readers saw the relevance differently. Your judgement was kept; use `judge` to change it:")
        print("\n".join(differ))


def coverage(g):
    """Two independent-ish searches: how much did both find? (Chapman's capture-recapture estimate)"""
    good = [p for p in g.papers.values() if (p["relevance"] or 0) >= 2]
    a = [any(v["how"] == "search" for v in p["found_via"]) for p in good]
    b = [any(v["how"] in ("cites", "cited by") for v in p["found_via"]) for p in good]
    both = sum(x and y for x, y in zip(a, b))
    # when one search holds nearly everything, the formula just returns what was found
    usable = both >= 5 and min(sum(a), sum(b)) - both >= 5
    total = (sum(a) + 1) * (sum(b) + 1) / (both + 1) - 1 if usable else None
    return dict(useful=len(good), by_search=sum(a), by_citations=sum(b), by_both=both, estimated_total=round(total) if total else None)


def cmd_status(a):
    g = load(a.folder)
    papers = g.papers.values()
    good = [p for p in papers if (p["relevance"] or 0) >= 2]
    print(f"Question: {g.data['question']}")
    print(f"{len(g.papers)} papers, {len(g.links)} citation links, {sum(p['seed'] for p in papers)} seeds")
    print("Judged:  ", {RELEVANCE.get(k, "not judged"): v for k, v in Counter(p["relevance"] for p in papers).items()})
    print("Useful, by source type:", dict(Counter(evidence(p)[0] for p in good)))
    print("Useful, by how much was read:", dict(Counter(p["read"] for p in good)))
    tried = any(x["did"] == "fetch" for x in g.data["log"])
    print("Useful, full text downloaded:", sum(bool(p["files"]) for p in good) if tried else "not tried yet, run `fetch`")
    c = coverage(g)
    print(f"Found by keywords {c['by_search']}, by citations {c['by_citations']}, by both {c['by_both']}")
    if c["estimated_total"]:
        print(f"Coverage: {c['useful']} useful papers found, very roughly {max(c['estimated_total'], c['useful'])} exist. "
              "It can't see papers that both searches missed or that nobody judged, so the real number is probably higher.")
    else:
        print("Coverage: can't be estimated, because the two searches found too few papers separately or together. Don't claim completeness.")


def label_slip(label, p):
    """A link such as [Smith 2019](doi) with the wrong name or year."""
    m = re.match(r"\W*([^\W\d_][\w'\u2019\-]+)(?:,? (?:et al\.?|(?:&|and) [^\W\d_][\w'\u2019\-]+))?,? \(?((?:19|20)\d\d)[a-z]?\)?\W*$", label)
    if not m:
        return None
    name, year = plain_name(m[1]), int(m[2])
    if p["authors"] and name not in {plain_name(part) for a in p["authors"] for part in [a, *re.split(r"[\s]+", a)]}:
        return f'the report calls it "{label}", but the first author is {p["authors"][0]}'
    if p["year"] and abs(p["year"] - year) > 1:
        return f'the report calls it "{label}", but it is from {p["year"]}'
    return None


def plain_name(text):
    return re.sub(r"[^a-z]", "", unicodedata.normalize("NFKD", text).lower())


def cmd_check(a):
    """Check a written report against the graph."""
    g, bad, seen, heading = load(a.folder), 0, set(), ""
    unread_ok = re.compile(r"\bnot (?:been )?read\b|\bunread\b|n['\u2019]t (?:be )?(?:read|get|open)|read (?:these|them) yourself|no free copy|library access|could not (?:be )?read", re.I)
    for block in re.split(r"\n\s*\n|\n(?=\s*[-*|]|\s*\d+\.)", Path(a.report).read_text(encoding="utf-8")):
        heading = next(iter(re.findall(r"^#+ .*|^\*\*[^*]+\*\*:?\s*$", block, re.M)[-1:]), heading)
        for text in re.findall(r"10\.\d{4,9}/[^\s\"<>\]|]+|arxiv\.org/(?:abs|pdf)/[\w.\-/]+", block, re.I):
            label = re.search(r"\[([^\]\[]+)\]\([^()\s]*" + re.escape(text.rstrip(").,;")), block)
            while text[-1] in ".,;:*'" or (text[-1] == ")" and text.count(")") > text.count("(")):
                text = text[:-1]
            key = g.lookup(text)
            p = g.papers.get(key) if key else None
            slip = label_slip(label[1], p) if label and p else None
            if slip:
                bad += 1
                print(f"PROBLEM  {key}: {slip}")
            if key in seen:
                continue
            seen.add(key or text)
            problem = None
            if not p:
                problem = "not in the graph"
            else:
                kind, why = evidence(p)
                if kind == "retracted" and not re.search(r"retract|withdrawn", block, re.I):
                    problem = "RETRACTED, and the report does not say so"
                elif kind == "lead" and not re.search(r"preprint|not (been )?peer|unreviewed|\blead\b|thesis|dissertation|report|book", block, re.I):
                    problem = f"not peer reviewed ({why}), and the report does not say so"
                elif p["read"] == "none" and not unread_ok.search(heading + " " + block):
                    problem = "cited but never read, and the report does not say so"
                elif (p["note"] or {}).get("quote_found") is False:
                    problem = "its summary has a quote that is not in the paper"
                elif (p["note"] or {}).get("numbers_missing"):
                    print(f"LOOK     {key}: its summary has {', '.join(p['note']['numbers_missing'])}, which the paper doesn't contain in that form")
            if problem:
                bad += 1
                print(f"PROBLEM  {key or text}: {problem}")
    print(f"{len(seen)} papers cited, {bad} problems")
    sys.exit(1 if bad else 0)


def cmd_export(a):
    folder = Path(a.folder)
    g = load(folder)
    core, near = g.core(), linked(g)
    keys = sorted(g.papers, key=lambda k: (-(g.papers[k]["relevance"] if g.papers[k]["relevance"] is not None else -1), -score(g, k, core)))
    with open(folder / "papers.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["relevance", "source_type", "source_detail", "title", "first_author", "year", "venue", "cited_by", "read", "finding",
                    "quality", "limits", "links_to_useful_papers", "file", "no_file_because", "link", "id"])
        for k in keys:
            p, n = g.papers[k], g.papers[k]["note"] or {}
            row = [RELEVANCE.get(p["relevance"], "not judged"), *evidence(p), p["title"], (p["authors"] or [""])[0], p["year"], p["venue"],
                   p["cited_by"], p["read"], n.get("finding", ""), n.get("quality", ""), n.get("limits", ""), len(near.get(k, set()) & core),
                   p["files"].get("pdf") or p["files"].get("txt") or "", "" if p["files"] else p.get("no_file", ""), url_of(p), k]
            # a leading = + - @ would run as a formula in a spreadsheet
            w.writerow(["'" + c if isinstance(c, str) and c[:1] in "=+-@" else c for c in row])
    with open(folder / "graph.graphml", "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n<graphml xmlns="http://graphml.graphdrawing.org/xmlns">\n')
        for name, kind in (("label", "string"), ("source_type", "string"), ("relevance", "int"), ("year", "int"), ("cited_by", "int")):
            f.write(f'<key id="{name}" for="node" attr.name="{name}" attr.type="{kind}"/>\n')
        f.write('<graph edgedefault="directed">\n')
        for k in keys:
            p = g.papers[k]
            values = {"label": re.sub(r"[\x00-\x1f]", " ", p["title"] or k), "source_type": evidence(p)[0], "relevance": p["relevance"],
                      "year": p["year"], "cited_by": p["cited_by"]}
            f.write(f"<node id={quoteattr(k)}>" + "".join(f'<data key="{n}">{escape(str(v))}</data>' for n, v in values.items() if v is not None) + "</node>\n")
        f.writelines(f"<edge source={quoteattr(x)} target={quoteattr(y)}/>\n" for x, y in sorted(g.links))
        f.write("</graph></graphml>\n")
    shown = [k for k in keys if (g.papers[k]["relevance"] or 0) >= 1 or g.papers[k]["seed"]][:a.max]
    place = {k: i for i, k in enumerate(shown)}
    nodes = []
    for k in shown:
        p, n = g.papers[k], g.papers[k]["note"] or {}
        kind, detail = evidence(p)
        nodes.append({"id": k, "title": p["title"] or k, "authors": p["authors"], "year": p["year"], "venue": p["venue"], "cited": p["cited_by"] or 0,
                      "kind": kind, "detail": detail, "rel": p["relevance"] or 0, "seed": p["seed"], "why": p["why"], "read": p["read"],
                      "finding": n.get("finding", ""), "limits": n.get("limits", ""), "quality": n.get("quality", ""), "quote": n.get("quote", ""),
                      "quoteOk": n.get("quote_found"), "url": url_of(p), "file": p["files"].get("pdf") or p["files"].get("txt") or ""})
    data = {"question": g.data["question"], "made": datetime.date.today().isoformat(), "total": len(g.papers), "coverage": coverage(g), "nodes": nodes,
            "links": [[place[x], place[y]] for x, y in sorted(g.links) if x in place and y in place]}
    page = (Path(__file__).resolve().parent.parent / "assets/graph.html").read_text(encoding="utf-8")
    page = page.replace("/*DATA*/null", json.dumps(data, ensure_ascii=False).replace("<", "\\u003c").replace("\u2028", " ").replace("\u2029", " "))
    (folder / "graph.html").write_text(page, encoding="utf-8")
    print(f"graph.html shows {len(shown)} papers; papers.csv and graph.graphml have all {len(g.papers)}\n{(folder / 'graph.html').resolve()}")


def url_of(p):
    ids = p["ids"]
    return ("https://doi.org/" + ids["doi"] if ids.get("doi") else "https://arxiv.org/abs/" + ids["arxiv"] if ids.get("arxiv")
            else f"https://pubmed.ncbi.nlm.nih.gov/{ids['pmid']}/" if ids.get("pmid") else f"https://pmc.ncbi.nlm.nih.gov/articles/{ids['pmcid']}/" if ids.get("pmcid")
            else "https://www.semanticscholar.org/paper/" + ids.get("s2", ""))


def main():
    top = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    subs = top.add_subparsers(dest="command", required=True)

    def command(name, run, text):
        s = subs.add_parser(name, help=text, description=text)
        s.add_argument("folder")
        s.set_defaults(run=run)
        return s

    s = command("init", cmd_init, "start a new graph")
    s.add_argument("--question", required=True, help="kept on this computer")
    s.add_argument("--terms", default="", help="words that make a paper relevant, separated by ; (kept on this computer, used for ranking)")
    s = command("search", cmd_search, "search three databases and add the results. The query is sent to them")
    s.add_argument("query")
    s.add_argument("--reviews", action="store_true", help="only reviews and meta-analyses")
    s.add_argument("--source", action="append", choices=["s2", "epmc", "crossref"])
    s.add_argument("--limit", type=int, default=40, help="per database")
    s.add_argument("--show", type=int, default=25)
    s = command("add", cmd_add, "add papers by DOI, link, arXiv, PubMed or PMC id")
    s.add_argument("ids", nargs="+")
    s.add_argument("--seed", action="store_true", help="a starting paper: its citations get followed")
    s.add_argument("--why", default="")
    s = command("expand", cmd_expand, "follow citations of the seeds and useful papers")
    s.add_argument("ids", nargs="*", help="default: every seed or useful paper not expanded yet")
    s.add_argument("--direction", choices=["back", "forward", "both"], default="both")
    s.add_argument("--papers", type=int, default=15, help="how many papers to expand now")
    s.add_argument("--max", type=int, default=500, help="most links to take per paper and direction")
    s.add_argument("--enrich", type=int, default=1000, help="how many new papers to look up right away")
    s = command("enrich", cmd_enrich, "look up missing details, journals and retractions")
    s.add_argument("--top", type=int)
    s.add_argument("--again", action="store_true", help="also check papers that were checked before")
    s = command("list", cmd_list, "list papers, best first")
    s.add_argument("--unjudged", action="store_true")
    s.add_argument("--min-relevance", type=int)
    s.add_argument("--kind", choices=["review", "study", "lead", "retracted"])
    s.add_argument("--top", type=int, default=60)
    s.add_argument("--json", nargs="?", const="-", help="with abstracts, to a file or to the screen")
    s.add_argument("--abstract", type=int, default=700, help="characters of abstract")
    s = command("judge", cmd_judge, 'record relevance from JSON files: [{"id", "relevance": 0-3, "why"}]')
    s.add_argument("files", nargs="+")
    s = command("fetch", cmd_fetch, "download free, legal full texts of useful papers")
    s.add_argument("--min-relevance", type=int, default=2)
    s.add_argument("--top", type=int, default=150)
    s = command("attach", cmd_attach, "add a PDF or text file that a person downloaded")
    s.add_argument("id")
    s.add_argument("file")
    s.add_argument("--force", action="store_true", help="accept a file in which the title was not found")
    s = command("queue", cmd_queue, "split unread papers into batches for Haiku and Sonnet readers")
    s.add_argument("--size", type=int, default=5, help="full papers per batch")
    s.add_argument("--retry", action="store_true", help="also give Sonnet the notes that were unsure or had a wrong quote")
    s = command("notes", cmd_notes, "import reader notes and check their quotes and numbers against the papers")
    s.add_argument("files", nargs="*")
    command("status", cmd_status, "counts, and a rough estimate of coverage")
    s = command("check", cmd_check, "check the papers a report cites")
    s.add_argument("report")
    s = command("export", cmd_export, "write graph.html, papers.csv and graph.graphml")
    s.add_argument("--max", type=int, default=600, help="most papers in graph.html")
    a = top.parse_args()
    a.run(a)


if __name__ == "__main__":
    main()
