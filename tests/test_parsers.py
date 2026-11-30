"""Проверка парсеров на реальных фрагментах ответов (сохранены 27.11.2026). Запуск: python3 tests/test_parsers.py"""
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import fulltext  # noqa: E402
from collector import clean_gnews_title, news_sitemap, normalized_title, parse_rss  # noqa: E402

GNEWS = """<rss><channel><item><title>Комитет госдоходов предупредил бизнес о рассылке уведомлений из-за расхождений по НДС - BES.media</title><link>https://news.google.com/rss/articles/CBMirwFBVV95cUxN?oc=5</link><guid isPermaLink="false">CBMirwFBVV95cUxN</guid><pubDate>Fri, 27 Nov 2026 10:35:00 GMT</pubDate><description>&lt;a href="https://news.google.com/rss/articles/CBMirwFBVV95cUxN?oc=5" target="_blank"&gt;Комитет госдоходов предупредил бизнес&lt;/a&gt;&amp;nbsp;&amp;nbsp;&lt;font color="#6f6f6f"&gt;BES.media&lt;/font&gt;</description><source url="https://bes.media">BES.media</source></item></channel></rss>"""

TENGRI = """<rss><channel><item>
					<title>Штормовые предупреждения в Казахстане. Астану и регионы накроют снег и метель</title>
					<link>https://tengrinews.kz/kazakhstan_news/shtormovyie-preduprejdeniya-kazahstane-astanu-regionyi-614071/</link>
					<guid>https://tengrinews.kz/kazakhstan_news/shtormovyie-preduprejdeniya-kazahstane-astanu-regionyi-614071/</guid>
					<description>&amp;quot;Казгидромет&amp;quot; объявил штормовые предупреждения на субботу, 28 ноября</description>
					<pubDate>Fri, 27 Nov 2026 21:45:00 +0500</pubDate>
</item></channel></rss>"""

def test_feeds():
    g = parse_rss(GNEWS)[0]
    assert g["source_url"] == "https://bes.media" and g["source_name"] == "BES.media"
    assert clean_gnews_title(g["title"], g["source_name"]).endswith("расхождений по НДС")
    assert g["published"].isoformat() == "2026-11-27T10:35:00+00:00"
    t = parse_rss(TENGRI)[0]
    assert t["published"].isoformat() == "2026-11-27T16:45:00+00:00"  # +0500 → UTC
    assert t["description"].startswith('"Казгидромет"')
    assert not t["body"]
    with_body = TENGRI.replace("</item>", "<content:encoded><![CDATA[<p>First paragraph.</p><p>Second paragraph.</p>]]></content:encoded></item>")
    body = parse_rss(with_body)[0]["body"]
    assert fulltext.feed_text(body) == "First paragraph.\n\nSecond paragraph."


def test_article_text():
    page = fulltext.ArticleHTML()
    page.feed('<nav><p>Menu</p></nav><div class="article-body"><h2>Heading</h2>'
              '<p>Article text.</p><aside><p>Recommendations</p></aside></div>'
              '<div><p>Outside body</p></div><footer><p>Contact</p></footer>')
    assert page.text() == "Heading\n\nArticle text."

    network = Mock()
    network.robots.return_value.can_fetch.return_value = True
    network.pace.return_value = True
    network.get.return_value = (
        '<script type="application/ld+json">{"isAccessibleForFree": false}</script>'
        '<article><p>' + 'Paid subscriber content. ' * 20 + '</p></article>',
        'text/html',
    )
    result = fulltext.extract("https://publisher.example/paid", network=network)
    assert result["status"] == "paywalled" and "text" not in result

    network.get.reset_mock()
    network.robots.return_value.can_fetch.return_value = False
    result = fulltext.extract("https://publisher.example/blocked", network=network)
    assert result["status"] == "blocked" and "text" not in result
    network.get.assert_not_called()


def test_enrichment_budget_and_cache():
    wrapper = "https://news.google.com/rss/articles/opaque"
    direct = "https://publisher.example/article"
    other = "https://publisher.example/other"
    sources = {"example": {"domain": "publisher.example"}}
    articles = [{"source_id": "example", "url": url} for url in (wrapper, direct, other)]
    with TemporaryDirectory() as directory, patch.object(fulltext, "CACHE", Path(directory) / "cache.json"):
        with patch.object(fulltext, "extract", return_value=fulltext.present("Article", direct)) as extract:
            fulltext.enrich_articles(articles, sources, limit=1, log=lambda _: None)
            extract.assert_called_once()
            assert extract.call_args.args[0] == direct
            assert [a["fulltext"]["status"] for a in articles] == ["link_only", "available", "deferred"]

        fresh = [{"source_id": "example", "url": url} for url in (other, direct)]
        with patch.object(fulltext, "extract") as extract:
            fulltext.enrich_articles(fresh, sources, limit=0, log=lambda _: None)
            extract.assert_not_called()
            assert [a["fulltext"]["status"] for a in fresh] == ["deferred", "available"]


def test_news_sitemap():
    def entry(url, title):
        return (f"<url><loc>{url}</loc><news:news><news:title>{title}</news:title>"
                "<news:publication_date>2026-11-27T10:30:00Z</news:publication_date></news:news></url>")

    url = "https://publisher.example/unique"
    xml = ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
           'xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">'
           + entry(url, "Unique headline!") + entry("https://wrong.example/untrusted", "Wrong site")
           + entry("https://publisher.example/one", "Same title")
           + entry("https://publisher.example/two", "Same title") + '</urlset>')
    matches = news_sitemap(xml, ("publisher.example",), None)
    assert matches[normalized_title("Unique headline")][0] == url
    assert matches[normalized_title("Same title")] is None
    assert normalized_title("Wrong site") not in matches


if __name__ == "__main__":
    test_feeds()
    test_article_text()
    test_enrichment_budget_and_cache()
    test_news_sitemap()
    print("OK: RSS, article text, cache and news sitemap")
