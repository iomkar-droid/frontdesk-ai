"""Live web lead source. OFF by default (config: lead_finder.source = web).

Polite by design: identifies itself, obeys robots.txt (unreachable robots.txt = skip the site), rate-limits per host,
caps pages per run, reads only the title and meta description of public pages, and removes emails/phone numbers.
Result: competitor candidates only. Prospects need structured need/gap data (paid data later).
"""
import re
import time
from urllib import robotparser
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from frontdesk.settings import cfg

PERSONAL = [re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), re.compile(r"\+?\d[\d\s().-]{8,}\d")]
MAX_BYTES = 200_000


def scrub(text: str) -> str:
    for p in PERSONAL:
        text = p.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


class WebSource:
    name = "web"

    def __init__(self, search=None, http=None, sleep=time.sleep, clock=time.monotonic):
        w = cfg("lead_finder")["web"]
        self.max_pages, self.delay, self.ua = w["max_pages"], w["delay_seconds"], w["user_agent"]
        self._search = search or self._ddg
        self.http = http or httpx.Client(timeout=8, follow_redirects=True, headers={"User-Agent": self.ua})
        self.sleep, self.clock = sleep, clock
        self._robots: dict[str, robotparser.RobotFileParser | None] = {}
        self._last_hit: dict[str, float] = {}

    @staticmethod
    def _ddg(query: str, n: int):
        from ddgs import DDGS
        return [{"href": r.get("href", ""), "title": r.get("title", ""), "body": r.get("body", "")} for r in DDGS().text(query, max_results=n)]

    def _wait_host(self, host: str) -> None:
        gap = self.delay - (self.clock() - self._last_hit.get(host, -1e9))
        if gap > 0:
            self.sleep(gap)
        self._last_hit[host] = self.clock()

    def allowed(self, url: str) -> bool:
        p = urlparse(url)
        if p.scheme not in ("http", "https") or not p.netloc:
            return False
        origin = f"{p.scheme}://{p.netloc}"
        if origin not in self._robots:
            rp = robotparser.RobotFileParser()
            try:
                self._wait_host(p.netloc)
                r = self.http.get(origin + "/robots.txt")
                if r.status_code in (404, 410):
                    rp.parse([])                                  # no robots.txt = no restrictions
                elif r.status_code == 200:
                    rp.parse(r.text.splitlines())
                else:
                    rp = None                                     # 401/403/5xx: stay away
            except httpx.HTTPError:
                rp = None
            self._robots[origin] = rp
        rp = self._robots[origin]
        return bool(rp and rp.can_fetch(self.ua, url))

    def read_page(self, url: str) -> dict | None:
        try:
            self._wait_host(urlparse(url).netloc)
            r = self.http.get(url)
        except httpx.HTTPError:
            return None
        if r.status_code != 200 or "html" not in r.headers.get("content-type", ""):
            return None
        soup = BeautifulSoup(r.text[:MAX_BYTES], "html.parser")
        meta = soup.find("meta", attrs={"name": "description"}) or soup.find("meta", attrs={"property": "og:description"})
        return {"title": scrub(soup.title.get_text()) if soup.title else "", "description": scrub(meta.get("content", "")) if meta else ""}

    def fetch(self, queries, country, limit=20):
        out, pages = [], 0
        for q in queries:
            self.sleep(self.delay)
            for hit in self._search(q, 5):
                if pages >= self.max_pages or len(out) >= limit:
                    return out
                url = hit.get("href", "")
                if not self.allowed(url):
                    continue
                pages += 1
                page = self.read_page(url)
                desc = (page or {}).get("description") or scrub(hit.get("body", ""))
                name = (page or {}).get("title") or scrub(hit.get("title", "")) or urlparse(url).netloc
                if desc:
                    out.append({"id": url, "name": name[:120], "website": url, "industry": "", "city": "", "country": country, "size": "",
                                "description": desc[:500], "has": [], "lacks": [], "source_ref": url})
        return out
