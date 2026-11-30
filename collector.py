#!/usr/bin/env python3
"""
QazNews Spectrum — сборщик новостей.

Источники данных (без API-ключей):
  • Google News RSS   — news.google.com/rss/search?q=site:<домен> [запрос] when:<окно>
  • RSS-ленты сайтов  — например tengrinews.kz/news.rss

Примеры:
  python3 collector.py                     # все свежие новости за 2 дня
  python3 collector.py --window 7d         # за неделю
  python3 collector.py --query "НДС"       # только по теме (поиск во всех источниках)

Результат: data/articles.json (+ копия в data/raw/ с отметкой времени).
Только стандартная библиотека Python 3.8+.
"""
import argparse
import hashlib
import http.client
import html
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from html.parser import HTMLParser
from tempfile import NamedTemporaryFile

import fulltext as article_text

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


# ---------------------------------------------------------------- HTTP
def http_get(url, timeout=6, retries=1):
    last = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ru,kk;q=0.8"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read(4 * 1024 * 1024 + 1)
                if len(raw) > 4 * 1024 * 1024:
                    raise ValueError("Лента больше лимита загрузки")
                charset = r.headers.get_content_charset() or "utf-8"
                return raw.decode(charset, errors="replace")
        except (OSError, ValueError, LookupError, http.client.HTTPException) as error:
            last = error
            if isinstance(error, urllib.error.HTTPError):
                error.close()
                if error.code < 500 or error.code == 503:
                    break
            if attempt < retries:
                time.sleep(.35)
    raise RuntimeError(f"{type(last).__name__}: {last}")


# ---------------------------------------------------------------- парсеры
def _tag(block, name):
    m = re.search(rf"<{name}\b[^>]*>([\s\S]*?)</{name}>", block)
    if not m:
        return ""
    val = m.group(1).strip()
    val = re.sub(r"^<!\[CDATA\[([\s\S]*?)\]\]>$", r"\1", val)
    return val


def strip_html(s):
    s = html.unescape(html.unescape(s or ""))
    s = re.sub(r"<br\s*/?>", " ", s)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def parse_date(s):
    s = (s or "").strip()
    if not s:
        return None
    try:
        dt = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_rss(xml_text):
    """Возвращает элементы RSS 2.0: title, link, published, description, source_url, source_name."""
    items = []
    for block in re.findall(r"<item\b[^>]*>([\s\S]*?)</item>", xml_text):
        src = re.search(r'<source\s+url="([^"]*)"[^>]*>([\s\S]*?)</source>', block)
        items.append({
            "title": strip_html(_tag(block, "title")),
            "link": html.unescape(_tag(block, "link")).strip(),
            "original_link": html.unescape(_tag(block, "feedburner:origLink") or _tag(block, "origLink") or _tag(block, "guid")).strip(),
            "published": parse_date(_tag(block, "pubDate")),
            "description": strip_html(_tag(block, "description")),
            "body": html.unescape(_tag(block, "content:encoded") or _tag(block, "yandex:full-text")),
            "description_markup": _tag(block, "description"),
            "source_url": src.group(1) if src else "",
            "source_name": strip_html(src.group(2)) if src else "",
        })
    if not items:
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return []
        for entry in root.findall("{*}entry"):
            link = next((x.get("href", "") for x in entry.findall("{*}link")
                         if x.get("rel", "alternate") == "alternate"), "")
            summary = entry.findtext("{*}summary", "")
            items.append({"title": strip_html(entry.findtext("{*}title", "")), "link": link,
                          "original_link": "", "published": parse_date(entry.findtext("{*}published") or entry.findtext("{*}updated")),
                          "description": strip_html(summary), "description_markup": summary,
                          "body": entry.findtext("{*}content", ""), "source_url": "", "source_name": ""})
    return items


# ---------------------------------------------------------------- источники
def gnews_url(domain, query, window):
    q = f"site:{domain}"
    if query:
        q = f"{query} {q}"
    if window:
        q += f" when:{window}"
    return ("https://news.google.com/rss/search?q=" + urllib.parse.quote(q)
            + "&hl=ru&gl=KZ&ceid=KZ:ru")


def clean_gnews_title(title, source_name):
    for sep in (" - ", " — "):
        if source_name and title.endswith(sep + source_name):
            return title[: -len(sep + source_name)].strip()
    return title


def norm_domain(url):
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def source_domains(src):
    return (src["domain"].split("/")[0], *src.get("article_domains", ()))


def normalized_title(title):
    return " ".join(re.findall(r"\w+", title.casefold()))


def news_sitemap(xml, domains, since):
    """Use only titled, dated URLs from an explicitly configured publisher sitemap."""
    items = {}
    for entry in (ET.fromstring(xml) if isinstance(xml, (str, bytes)) else xml).findall("{*}url"):
        news = entry.find("{*}news")
        if news is None:
            continue
        title = news.findtext("{*}title", "")
        published = parse_date(news.findtext("{*}publication_date", ""))
        link = entry.findtext("{*}loc", "").strip()
        if not title or not published or (since and published < since) or not article_text.publisher_url(link, domains):
            continue
        # Ambiguous matches remain blank. Google News may index two distinct articles with the same headline.
        key = normalized_title(title)
        if key not in items:
            items[key] = (link, published)
        elif items[key] and items[key][0] != link:
            items[key] = None
    return items


def merge_links(found, candidates):
    for title, match in candidates.items():
        if title not in found:
            found[title] = match
        elif not match or not found[title] or found[title][0] != match[0]:
            found[title] = None


class FeedLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = []

    def handle_starttag(self, tag, attrs):
        if tag != "link":
            return
        attrs = dict(attrs)
        if ("alternate" in (attrs.get("rel") or "").lower().split() and
                attrs.get("type") in {"application/rss+xml", "application/atom+xml"} and attrs.get("href")):
            self.urls.append(attrs["href"])


def publisher_links(src, since, network, deadline):
    """Получить прямые ссылки из тех RSS и карт, которые публикует сам издатель."""
    domains = source_domains(src)
    home = "https://" + domains[0] + "/"
    fetched, sitemap_matches, feeds = set(), {}, []
    explicit = [f["url"] for f in src["fetch"] if f["type"] == "news_sitemap"]

    def get(url):
        for _ in range(3):
            if (url in fetched or not article_text.publisher_url(url, domains)
                    or time.monotonic() >= deadline):
                return "", url
            fetched.add(url)
            rules = network.robots(url, deadline)
            if not rules.can_fetch(article_text.BOT, url) or not network.pace(article_text.host_of(url), rules.crawl_delay(article_text.BOT), deadline):
                return "", url
            try:
                response, _ = network.get(url, deadline, 4 * 1024 * 1024, timeout=4)
                return response, url
            except urllib.error.HTTPError as error:
                location, code = error.headers.get("Location"), error.code
                error.close()
                if code in {301, 302, 303, 307, 308} and location:
                    url = urllib.parse.urljoin(url, location)
                    continue
                if code in {429, 503}:
                    with network.lock:
                        network.back_off.add(article_text.host_of(url))
                return "", url
            except (OSError, ValueError, LookupError, EOFError, http.client.HTTPException):
                return "", url
        return "", url

    feed_urls = [f["url"] for f in src["fetch"] if f["type"] == "rss"]
    discovered = network.sitemap_urls(home, deadline)
    sitemap_urls = list(dict.fromkeys(explicit + list(discovered)))

    if not feed_urls:
        markup, final_home = get(home)
        parser = FeedLinks()
        parser.feed(markup)
        feed_urls = [urllib.parse.urljoin(final_home, url) for url in parser.urls[:3]]
    for url in feed_urls[:3]:
        xml, final = get(url)
        for item in parse_rss(xml):
            link = next((urllib.parse.urljoin(final, value) for value in (item["link"], item["original_link"])
                         if value and article_text.publisher_url(urllib.parse.urljoin(final, value), domains)), None)
            if link and item["published"] and (not since or item["published"] >= since):
                feeds.append({**item, "link": link, "via": "RSS"})

    def recent_first(url):
        path = urllib.parse.urlsplit(url).path.lower()
        return not bool(re.search(r"news|recent|google|новост", path))

    attempted = set()
    while sitemap_urls and len(attempted) < 5 and time.monotonic() < deadline:
        sitemap_urls.sort(key=recent_first)
        url = sitemap_urls.pop(0)
        if url in attempted:
            continue
        attempted.add(url)
        xml, _ = get(url)
        try:
            root = ET.fromstring(xml)
        except ET.ParseError:
            continue
        if root.tag.rsplit("}", 1)[-1] == "sitemapindex":
            children = []
            for node in root.findall("{*}sitemap"):
                child = node.findtext("{*}loc", "").strip()
                published = parse_date(node.findtext("{*}lastmod"))
                if article_text.publisher_url(child, domains) and (not since or not published or published >= since):
                    children.append((child, published or datetime.min.replace(tzinfo=timezone.utc)))
            children.sort(key=lambda entry: entry[1], reverse=True)
            sitemap_urls = [child for child, _ in children[:5]] + sitemap_urls
        else:
            merge_links(sitemap_matches, news_sitemap(root, domains, since))
    return feeds, sitemap_matches


def _apply_publisher_links(items, src, feeds, sitemap):
    domains = source_domains(src)
    matches = dict(sitemap)
    feed_by_url = {item["link"]: item for item in feeds}
    by_title = {}
    for item in feeds:
        if item["title"] and item["published"]:
            merge_links(by_title, {normalized_title(item["title"]): (item["link"], item["published"])})
    merge_links(matches, by_title)
    for item in items:
        if article_text.publisher_url(item["link"], domains):
            continue
        match = matches.get(normalized_title(item["title"]))
        if match and item["published"] and abs(item["published"] - match[1]) <= timedelta(hours=24):
            item["link"] = match[0]
            feed = feed_by_url.get(item["link"])
            if feed:
                item["body"] = feed.get("body", "")
                item["description_markup"] = feed.get("description_markup", "")


def recover_publisher_links(articles, sources, log=print):
    pending = {}
    for article in articles:
        src = sources.get(article["source_id"])
        if (src and article_text.host_of(article.get("url", "")) == "news.google.com"
                and (article.get("fulltext") or {}).get("status") != "available"):
            pending.setdefault(src["id"], []).append({"link": article["url"], "title": article["title"],
                                                       "published": parse_date(article["published"]), "article": article})
    network = article_text.Network()
    found = 0

    def job(sid, items):
        dates = [item["published"] for item in items if item["published"]]
        since = min(dates) - timedelta(days=1) if dates else None
        feeds, sitemap = publisher_links(sources[sid], since, network, time.monotonic() + 10)
        _apply_publisher_links(items, sources[sid], feeds, sitemap)
        return items

    with ThreadPoolExecutor(max_workers=10) as pool:
        for future in as_completed([pool.submit(job, sid, items) for sid, items in pending.items()]):
            try:
                items = future.result()
            except (OSError, ValueError, RecursionError) as error:
                log(f"    Прямые ссылки: {type(error).__name__}")
                continue
            for item in items:
                article = item["article"]
                if item["link"] == article["url"]:
                    continue
                article["discovery_url"] = article["url"]
                article["url"] = item["link"]
                found += 1
                body = rss_body(item)
                if body:
                    article.update(fulltext=article_text.present(body, item["link"]), text_via="feed")
    log(f"    Прямые ссылки издателей: найдено {found}")
    return found


def matches_query(text, query):
    if not query:
        return True
    words = [w[:5] for w in re.findall(r"\w{3,}", query.lower())]
    t = text.lower()
    return all(w in t for w in words)


def fetch_source(src, query, window, since):
    """Собирает статьи одного СМИ всеми способами из fetch[]. Возвращает (статьи, статус)."""
    out, errors, methods = [], [], []
    domains = source_domains(src)
    for f in src.get("fetch", []):
        try:
            if f["type"] == "gnews":
                for it in parse_rss(http_get(gnews_url(src["domain"], query, window))):
                    d = norm_domain(it["source_url"])
                    if d and not any(d == host or d.endswith("." + host) or host.endswith("." + d) for host in domains):
                        continue
                    link = next((url for url in (it["link"], it["original_link"])
                                 if article_text.publisher_url(url, domains)), it["link"])
                    out.append({**it, "link": link, "title": clean_gnews_title(it["title"], it["source_name"]), "via": "Google News"})
                methods.append("gnews")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{f['type']}: {e}")
    try:
        feeds, sitemap = publisher_links(src, since, article_text.Network(), time.monotonic() + 10)
        _apply_publisher_links(out, src, feeds, sitemap)
        if feeds:
            methods.append("rss")
            out.extend(item for item in feeds if matches_query(item["title"] + " " + item["description"], query))
        if sitemap:
            methods.append("news_sitemap")
    except (OSError, ValueError, RecursionError) as error:
        errors.append(f"publisher: {type(error).__name__}")
    out.sort(key=lambda item: item["via"] == "Google News")
    return out, {"ok": bool(methods), "count": 0, "methods": methods, "errors": errors}


def rss_body(item):
    body = article_text.feed_text(item.get("body"))
    if body:
        return body
    # Некоторые ленты кладут статью целиком в description. Требуем разметку абзацев,
    # достаточную длину и отсутствие типичного обрыва анонса.
    markup = html.unescape(item.get("description_markup", ""))
    if len(re.findall(r"<p\b", markup, re.I)) >= 3:
        text = article_text.feed_text(markup)
        if len(text) >= 1200 and not re.search(r"(?:\.{3}|…|читать далее|read more)\s*$", text, re.I):
            return text
    return ""


def article_id(src_id, title, link):
    key = src_id + "|" + re.sub(r"\W+", "", title.lower())[:120]
    return hashlib.md5(key.encode()).hexdigest()[:12]


def load_config():
    return json.loads((ROOT / "config" / "sources.json").read_text(encoding="utf-8"))


def window_to_delta(window):
    m = re.fullmatch(r"(\d+)([hd])", window or "")
    if not m:
        return None
    try:
        n = int(m.group(1))
        return timedelta(hours=n) if m.group(2) == "h" else timedelta(days=n)
    except (ValueError, OverflowError):
        return None


def collect(query=None, window="2d", workers=10, log=print, fulltext=True):
    cfg = load_config()
    delta = window_to_delta(window)
    since = datetime.now(timezone.utc) - delta if delta else None
    started = time.time()
    articles, status = {}, {}
    sources = {src["id"]: src for src in cfg["sources"]}
    source_order = {src_id: i for i, src_id in enumerate(sources)}

    def job(src):
        return src, *fetch_source(src, query, window, since)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for future in as_completed([ex.submit(job, src) for src in cfg["sources"]]):
            src, items, st = future.result()
            n = 0
            for it in items:
                if not it.get("title") or not article_text.host_of(it["link"]):
                    continue
                aid = article_id(src["id"], it["title"], it["link"])
                if aid in articles:
                    continue
                body = it.get("text") or rss_body(it)
                article = {
                    "id": aid, "source_id": src["id"], "title": it["title"],
                    "url": it["link"], "published": it["published"].isoformat() if it.get("published") else None,
                    "snippet": (it.get("text") or (it.get("description", "") if it["via"] == "RSS" else ""))[:400],
                    "via": it["via"], "views": it.get("views"),
                }
                if body:
                    article.update(fulltext=article_text.present(body, article["url"]), text_via="feed")
                articles[aid] = article
                n += 1
            st["count"] = n
            status[src["id"]] = st
            log(f"  {'✓' if st['ok'] else '✗'} {src['name']:<22} {n:>4}  {'; '.join(st['errors'])[:90]}")

    feeds_seconds = round(time.time() - started, 1)
    result = {
        "meta": {
            "collected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "query": query, "window": window, "mode": "live",
            "feeds_seconds": feeds_seconds,
        },
        "source_status": status,
        "articles": sorted(articles.values(), key=lambda a: (a["published"] or "", -source_order[a["source_id"]]), reverse=True),
    }
    if fulltext:
        log(f"    Ленты: {len(articles)} публикаций за {feeds_seconds} с")
        article_text.enrich_articles(result["articles"], sources, log=log)
    result["meta"]["seconds"] = round(time.time() - started, 1)
    return result


def restore_saved_texts(articles, directory, sources=None):
    """Повторно использует проверенный текст точно той же публикации из локального архива."""
    pending = {a["id"]: a for a in articles if (a.get("fulltext") or {}).get("status") != "available"}
    count = 0
    for path in sorted(directory.glob("articles-*.json"), reverse=True)[:8]:
        if not pending:
            break
        try:
            previous = json.loads(path.read_text(encoding="utf-8-sig"))["articles"]
        except (OSError, ValueError, KeyError):
            continue
        for old in previous:
            article = pending.get(old["id"])
            full = old.get("fulltext") or {}
            if (not article or full.get("status") != "available" or not full.get("text")
                    or not all(article.get(k) == old.get(k) for k in ("source_id", "title"))):
                continue
            if old.get("url") != article.get("url"):
                current_date, old_date = parse_date(article.get("published")), parse_date(old.get("published"))
                src = (sources or {}).get(article["source_id"])
                if (not current_date or not old_date or abs(current_date - old_date) > timedelta(hours=1)
                        or article_text.host_of(article.get("url", "")) != "news.google.com"
                        or not src or not article_text.publisher_url(old.get("url", ""), source_domains(src))):
                    continue
                article["discovery_url"] = article["url"]
                article["url"] = old["url"]
            elif article.get("published") != old.get("published"):
                continue
            article["fulltext"] = full
            if old.get("text_via"):
                article["text_via"] = old["text_via"]
            pending.pop(old["id"])
            count += 1
    return count


def write_atomic(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(text)
            handle.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


RAW_KEEP = 24


def save(result, name="articles.json"):
    DATA.mkdir(exist_ok=True)
    (DATA / "raw").mkdir(exist_ok=True)
    text = json.dumps(result, ensure_ascii=False, indent=1)
    write_atomic(DATA / name, text)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    (DATA / "raw" / f"{Path(name).stem}-{stamp}.json").write_text(text, encoding="utf-8")
    # Автообновление сохраняет снимок каждые 5 минут: держим только последние RAW_KEEP, иначе архив растёт на гигабайты в сутки.
    old = sorted((DATA / "raw").glob(f"{Path(name).stem}-*.json"))[:-RAW_KEEP]
    for path in old:
        try:
            path.unlink()
        except OSError:
            pass


def main():
    ap = argparse.ArgumentParser(description="Сбор новостей казахстанских СМИ")
    ap.add_argument("--query", "-q", help="тема для поиска, например «НДС»")
    ap.add_argument("--window", "-w", default="2d", help="окно: 12h, 2d, 7d, 30d (по умолчанию 2d)")
    args = ap.parse_args()
    print(f"Сбор: запрос={args.query or '—'}, окно={args.window}")
    res = collect(args.query, args.window)
    save(res)
    ok = sum(1 for s in res["source_status"].values() if s["count"])
    print(f"\nГотово: {len(res['articles'])} статей из {ok} источников за {res['meta']['seconds']} с → data/articles.json")
    if not res["articles"]:
        print("Ничего не собрано — проверьте интернет.", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
