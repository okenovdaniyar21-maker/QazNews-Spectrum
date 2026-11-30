"""Bounded collection of public publisher article text."""
import gzip
import hashlib
import io
import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from html.parser import HTMLParser
from pathlib import Path
from tempfile import NamedTemporaryFile

CACHE = Path(__file__).resolve().parent / "data" / "fulltext_cache.json"
CACHE_LOCK = threading.Lock()
CACHE_VERSION = 2
BOT = "QazNewsSpectrum"
MAX_CHARS = 12000
MAX_PER_RUN = 180
MAX_BYTES = 2 * 1024 * 1024
MAX_SECONDS = 28
HOST_CONCURRENCY = 3
WORKERS = 12
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
PAYWALL = re.compile(r'subscribe to (?:continue|read)|оформите подписку|только для подписчиков|"isAccessibleForFree"\s*:\s*(?:false|"false")', re.I)
NOISE = re.compile(r"(?:^|[\s_-])(?:menu|nav|related|recommendations|sidebar|share|comments?|banner|cookie|advert|social|breadcrumb|newsletter|top-news|report-news)(?:[\s_-]|$)", re.I)
BODY_CLASS = re.compile(r"(?:article|post|news|entry)[_-]+(?:body|text|content)(?:\b|_)", re.I)


class ArticleHTML(HTMLParser):
    """Collect visible paragraphs in article scopes. Never flatten the whole page."""

    def __init__(self, fragment=False):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.parts = []
        self.fallback = []
        self.structured = []
        self.ld_json = None
        self.fragment = fragment

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and (attrs.get("type") or "").split(";")[0].strip().lower() == "application/ld+json":
            self.ld_json = []
        label = (attrs.get("class") or "") + " " + (attrs.get("id") or "")
        skip, scope, paragraph = self.stack[-1][1:] if self.stack else (False, 0, None)
        skip = skip or tag in {"head", "script", "style", "nav", "header", "footer", "aside", "form", "noscript", "svg", "template", "figure"}
        skip = skip or "hidden" in attrs or attrs.get("aria-hidden") == "true" or bool(NOISE.search(label))
        if tag == "article" or attrs.get("itemprop") == "articleBody" or BODY_CLASS.search(label):
            scope = 2
        elif tag == "main" and scope == 0:
            scope = 1
        if not skip and tag in {"p", "h2", "h3", "blockquote", "li"}:
            paragraph = []
            if scope >= 2 or self.fragment:
                self.parts.append(paragraph)
            elif tag == "p":
                self.fallback.append(paragraph)
        if tag not in VOID:
            self.stack.append((tag, skip, scope, paragraph))
        elif tag == "br" and paragraph is not None and not skip:
            paragraph.append("\n")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag == "script" and self.ld_json is not None:
            try:
                self.structured.append(json.loads("".join(self.ld_json)))
            except (ValueError, RecursionError):
                pass
            self.ld_json = None
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        if self.ld_json is not None:
            self.ld_json.append(data)
        if self.stack:
            _, skip, _, paragraph = self.stack[-1]
            if not skip and paragraph is not None:
                paragraph.append(data)

    def text(self):
        primary = [" ".join("".join(p).split()) for p in self.parts]
        primary = list(dict.fromkeys(p for p in primary if p))
        if primary:
            return "\n\n".join(primary)
        fallback = [" ".join("".join(p).split()) for p in self.fallback]
        substantial = list(dict.fromkeys(p for p in fallback if len(p) >= 85))
        return "\n\n".join(substantial) if len(substantial) >= 3 else ""


    def public_structured_text(self):
        queue = deque(self.structured)
        while queue:
            obj = queue.popleft()
            if isinstance(obj, list):
                queue.extend(obj)
            if not isinstance(obj, dict):
                continue
            queue.append(obj.get("@graph"))
            queue.append(obj.get("mainEntity"))
            kind = obj.get("@type", [])
            kinds = [kind] if isinstance(kind, str) else kind
            body = obj.get("articleBody")
            if (isinstance(kinds, list) and any(isinstance(k, str) and
                    k.rstrip("/").rsplit("/", 1)[-1].endswith("Article") for k in kinds)
                    and str(obj.get("isAccessibleForFree")).lower() == "true" and isinstance(body, str)):
                text = feed_text(body)
                if len(text) >= 220:
                    return text
        return ""


def feed_text(markup):
    if not markup or PAYWALL.search(markup):
        return ""
    if not re.search(r"<[a-z][^>]*>", markup, re.I):
        return " ".join(markup.split())
    parser = ArticleHTML(fragment=True)
    parser.feed("<p>" + markup + "</p>" if not re.search(r"<(?:p|li|blockquote)\b", markup, re.I) else markup)
    return parser.text()


def present(text, url):
    return {"status": "available", "text": text[:MAX_CHARS], "url": url,
            "chars": min(len(text), MAX_CHARS), "truncated": len(text) > MAX_CHARS}


def status(name, reason, url):
    return {"status": name, "reason": reason, "url": url}


def host_of(url):
    try:
        parsed = urllib.parse.urlsplit(url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username
                or parsed.password or parsed.port not in {None, 80, 443}):
            return ""
        return parsed.hostname.lower().removeprefix("www.")
    except ValueError:
        return ""


def publisher_url(url, domains):
    host = host_of(url)
    return bool(host and any(host == domain or host.endswith("." + domain) for domain in domains))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Network:
    def __init__(self):
        self.opener = urllib.request.build_opener(NoRedirect())
        self.lock = threading.Lock()
        self.robot_locks = {}
        self.rules = {}
        self.sitemaps = {}
        self.next_request = {}
        self.back_off = set()

    def get(self, url, deadline, max_bytes=MAX_BYTES, timeout=6):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        request = urllib.request.Request(url, headers={"User-Agent": BOT, "Accept-Language": "ru,kk;q=0.8"})
        with self.opener.open(request, timeout=min(timeout, remaining)) as response:
            data = bytearray()
            while len(data) <= max_bytes and time.monotonic() < deadline:
                chunk = response.read1(min(65536, max_bytes + 1 - len(data)))
                if not chunk:
                    if data.startswith(b"\x1f\x8b"):
                        with gzip.GzipFile(fileobj=io.BytesIO(data)) as archive:
                            data = archive.read(max_bytes + 1)
                        if len(data) > max_bytes:
                            raise ValueError("Compressed response exceeded download budget")
                    charset = response.headers.get_content_charset() or "utf-8"
                    return data.decode(charset, "replace"), response.headers.get_content_type()
                data.extend(chunk)
        raise ValueError("Response exceeded download budget")

    def robots(self, url, deadline):
        p = urllib.parse.urlsplit(url)
        origin = f"{p.scheme}://{p.netloc}"
        with self.lock:
            lock = self.robot_locks.setdefault(origin, threading.Lock())
        with lock:
            if origin not in self.rules:
                robots = urllib.robotparser.RobotFileParser()
                robots_url = origin + "/robots.txt"

                def read_rules(target):
                    text, mime = self.get(target, deadline, 512 * 1024, timeout=8)
                    if mime != "text/html" and not text.lstrip().startswith("<"):
                        lines = text.splitlines()
                        robots.parse(lines)
                        self.sitemaps[origin] = [
                            urllib.parse.urljoin(target, line.split(":", 1)[1].split("#", 1)[0].strip())
                            for line in lines if line.strip().lower().startswith("sitemap:")
                        ]

                try:
                    read_rules(robots_url)
                except urllib.error.HTTPError as error:
                    code, location = error.code, error.headers.get("Location")
                    error.close()
                    if code in {301, 302, 303, 307, 308} and location:
                        target = urllib.parse.urljoin(robots_url, location)
                        if host_of(target) == host_of(robots_url):
                            try:
                                read_rules(target)
                            except (OSError, ValueError, LookupError, EOFError, http.client.HTTPException):
                                pass
                    elif code in {404, 410}:
                        robots.allow_all = True
                    elif code in {401, 403}:
                        robots.disallow_all = True
                except (OSError, ValueError, LookupError, EOFError, http.client.HTTPException):
                    pass
                self.rules[origin] = robots
            return self.rules[origin]

    def sitemap_urls(self, url, deadline):
        self.robots(url, deadline)
        parsed = urllib.parse.urlsplit(url)
        return self.sitemaps.get(f"{parsed.scheme}://{parsed.netloc}", ())

    def pace(self, host, delay, deadline):
        with self.lock:
            now = time.monotonic()
            slot = max(now, self.next_request.get(host, now))
            if host in self.back_off or slot >= deadline:
                return False
            self.next_request[host] = slot + max(.2, delay or 0)
        if slot > now:
            time.sleep(slot - now)
        with self.lock:
            return host not in self.back_off


def extract(url, domains=None, network=None, deadline=None):
    domains = (host_of(url),) if domains is None else domains
    network = network or Network()
    deadline = deadline or time.monotonic() + 9
    site = url
    for _ in range(4):
        if not publisher_url(site, domains):
            return status("unavailable", "Не найден прямой адрес статьи у издателя", url)
        rules = network.robots(site, deadline)
        if not (rules.last_checked or rules.allow_all or rules.disallow_all):
            return status("unavailable", "Не удалось проверить правила сайта", url)
        if not rules.can_fetch(BOT, site):
            return status("blocked", "Правила издателя ограничивают автоматическое получение", url)
        if not network.pace(host_of(site), rules.crawl_delay(BOT), deadline):
            return status("deferred", "Получение текста отложено", url)
        try:
            page, mime = network.get(site, deadline)
        except urllib.error.HTTPError as error:
            code, location = error.code, error.headers.get("Location")
            error.close()
            if code in {301, 302, 303, 307, 308} and location:
                site = urllib.parse.urljoin(site, location)
                continue
            if code in {429, 503}:
                with network.lock:
                    network.back_off.add(host_of(site))
            if code in {401, 402, 403, 451}:
                return status("blocked", "Издатель ограничил доступ к странице", url)
            return status("unavailable", "Страница временно недоступна", url)
        except (OSError, ValueError, LookupError, EOFError, http.client.HTTPException):
            return status("unavailable", "Не удалось загрузить страницу в отведённое время", url)
        if mime not in {"text/html", "application/xhtml+xml"}:
            return status("unavailable", "Страница не содержит текста статьи", url)
        if PAYWALL.search(page):
            return status("paywalled", "Текст доступен по подписке", url)
        parser = ArticleHTML()
        parser.feed(page)
        text = parser.text()
        if len(text) < 220:
            text = parser.public_structured_text()
        if len(text) >= 220:
            return present(text, site)
        return status("unavailable", "На странице не найден открытый текст статьи", url)
    return status("unavailable", "Не удалось открыть страницу издателя", url)


def _load_cache():
    try:
        data = json.loads(CACHE.read_text(encoding="utf-8"))
        entries = data.get("entries")
        if data.get("version") != CACHE_VERSION or not isinstance(entries, dict):
            return {}
        return {key: value for key, value in entries.items()
                if isinstance(value, list) and len(value) == 2 and isinstance(value[0], (int, float))
                and isinstance(value[1], dict) and value[1].get("status")}
    except (OSError, ValueError, AttributeError, KeyError):
        return {}


def _save_updates(updates):
    with CACHE_LOCK:
        cache = _load_cache()
        now = time.time()
        cache = {key: value for key, value in cache.items() if value[0] > now}
        cache.update(updates)
        CACHE.parent.mkdir(exist_ok=True)
        with NamedTemporaryFile(mode="w", dir=CACHE.parent, encoding="utf-8", delete=False) as handle:
            temp = Path(handle.name)
            try:
                json.dump({"version": CACHE_VERSION, "entries": cache}, handle, ensure_ascii=False)
                handle.close()
                temp.replace(CACHE)
            finally:
                temp.unlink(missing_ok=True)


def enrich_articles(articles, sources, limit=MAX_PER_RUN, log=print):
    """Use feeds and cache first, then run a bounded, rate-limited publisher queue."""
    with CACHE_LOCK:
        cache = _load_cache()
    queue, jobs = deque(), {}
    now = time.time()
    for article in articles:
        url = article.get("url", "")
        existing = article.get("fulltext") or {}
        if existing.get("status") == "available" and existing.get("text"):
            continue
        source = sources.get(article.get("source_id"), {})
        domain = source.get("domain", "").split("/")[0]
        domains = (domain, *source.get("article_domains", ()))
        if not publisher_url(url, domains):
            article["fulltext"] = status("link_only", "Доступна только ссылка-посредник", url)
            continue
        key = hashlib.sha256(url.encode()).hexdigest()
        cached = cache.get(key)
        if cached and cached[0] > now:
            article["fulltext"] = cached[1]
            continue
        article["fulltext"] = status("deferred", "Текст ещё не проверен", url)
        if key not in jobs:
            jobs[key] = (url, domains, [])
            queue.append(key)
        jobs[key][2].append(article)

    total = min(limit, len(queue))
    log(f"    Тексты: {total} прямых адресов в очереди ({len(queue)} без кэша)")
    if not total:
        log(f"    Тексты: {sum(a['fulltext']['status'] == 'available' for a in articles)}/{len(articles)} доступно")
        return

    deadline = time.monotonic() + MAX_SECONDS
    network, active, updates, host_counts = Network(), {}, {}, Counter()
    submitted = completed = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        while queue or active:
            if submitted < total and time.monotonic() < deadline:
                for _ in range(len(queue)):
                    if len(active) >= WORKERS or submitted >= total:
                        break
                    key = queue.popleft()
                    url, domains, _ = jobs[key]
                    host = host_of(url)
                    if host_counts[host] >= HOST_CONCURRENCY:
                        queue.append(key)
                        continue
                    future = pool.submit(extract, url, domains, network, deadline)
                    active[future] = (key, host)
                    host_counts[host] += 1
                    submitted += 1
            if not active:
                break
            finished, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in finished:
                key, host = active.pop(future)
                host_counts[host] -= 1
                try:
                    result = future.result()
                except (OSError, ValueError, RecursionError, http.client.HTTPException) as error:
                    url = jobs[key][0]
                    result = status("unavailable", "Не удалось обработать страницу издателя", url)
                    log(f"    Тексты: {host} — {type(error).__name__}")
                if result["status"] != "deferred":
                    ttl = 86400 if result["status"] in {"available", "blocked", "paywalled"} else 900
                    updates[key] = (time.time() + ttl, result)
                for article in jobs[key][2]:
                    article["fulltext"] = result
                completed += 1
                if completed % 20 == 0:
                    log(f"    Тексты: проверено {completed}/{total} прямых адресов")
    if updates:
        try:
            _save_updates(updates)
        except OSError:
            log("    Тексты получены, но сохранить их в кэш не удалось")
    available = sum(a["fulltext"]["status"] == "available" for a in articles)
    log(f"    Тексты: {available}/{len(articles)} доступно, обработано {completed}/{total} адресов")
