"""Google News search sources: the query URL and the mention filter in fetch."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import Engine
from sqlmodel import Session, select

from radar.db import repo
from radar.db.models import FeedItem
from radar.enums import FetchMethod, RunStatus, SourceKind, SourceLabel
from radar.settings import NewsConfig, Settings
from radar.sources import news
from radar.sources.base import FeedEntry
from tests.fakeweb import FakeWeb, rss
from tests.test_fetch_stage import rfc822, run


def entry(title: str, text: str = "") -> FeedEntry:
    return FeedEntry(guid=title, url="https://news.google.com/x", title=title,
                     published_at=None, text=text)  # fmt: skip


def test_search_url() -> None:
    url = news.search_url(" Acme Corp ", NewsConfig(language="en-GB", country="GB", days=3))
    assert url == (
        "https://news.google.com/rss/search?q=%22Acme+Corp%22+when%3A3d&hl=en-GB&gl=GB&ceid=GB:en"
    )
    assert news.is_news_url(url)
    assert not news.is_news_url("https://acme.io/news")


def test_mentions_whole_name_or_domain() -> None:
    assert news.mentions(entry("Acme raises Series B"), "Acme", "acme.io")
    assert news.mentions(entry("Funding round", "ACME's new CEO"), "Acme", "acme.io")
    assert news.mentions(entry("Launch", "see acme.io/blog"), "Acme", "acme.io")
    assert not news.mentions(entry("Acmeville council meets"), "Acme", "acme.io")
    assert not news.mentions(entry("Weather today"), "Acme", "acme.io")


def test_fetch_keeps_only_items_about_the_competitor(engine: Engine, tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data")
    url = news.search_url("Acme", settings.news)
    with Session(engine) as s:
        c = repo.add_competitor(s, name="Acme", domain="acme.io")
        assert c.id is not None
        repo.add_source(s, competitor_id=c.id, url=url, kind=SourceKind.NEWS,
                        method=FetchMethod.RSS, label=SourceLabel.NEWSROOM)  # fmt: skip
    web = FakeWeb()
    web.xml(url, rss([
        ("a", "https://news.google.com/a", "Acme launches an AI assistant", rfc822(1)),
        ("b", "https://news.google.com/b", "Acmeville opens a new library", rfc822(1)),
        ("c", "https://news.google.com/c", "Road works in Springfield", rfc822(2)),
    ], title="Google News"))  # fmt: skip

    r = run(engine, settings, web)
    assert r.status is RunStatus.DONE
    with Session(engine) as s:
        assert [i.guid for i in s.exec(select(FeedItem)).all()] == ["a"]
    assert web.requested("https://news.google.com/a") == 0  # news articles are never fetched
