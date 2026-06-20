import asyncio
import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable
from urllib.parse import urljoin, urlparse, urlunparse

import discord
import requests
from bs4 import BeautifulSoup, Tag
from dotenv import load_dotenv


FOREX_FACTORY_BASE_URL = "https://www.forexfactory.com"
DEFAULT_NEWS_URL = f"{FOREX_FACTORY_BASE_URL}/news"
DEFAULT_POLL_SECONDS = 30
REQUEST_TIMEOUT_SECONDS = 20
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0 Safari/537.36"
)


@dataclass(frozen=True)
class NewsArticle:
    title: str
    source: str
    published: str
    url: str
    comments: int
    thumbnail_url: str | None = None


class PostedArticleStore:
    def __init__(self, database_path: str) -> None:
        self.database_path = database_path
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.database_path)

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS posted_articles (
                    url TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    source TEXT NOT NULL,
                    published TEXT NOT NULL,
                    comments INTEGER NOT NULL DEFAULT 0,
                    thumbnail_url TEXT,
                    first_seen_at TEXT NOT NULL,
                    posted_at TEXT
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_posted_articles_first_seen_at
                ON posted_articles(first_seen_at)
                """
            )

    def has_seen(self, url: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM posted_articles WHERE url = ? LIMIT 1", (url,)
            ).fetchone()
        return row is not None

    def mark_seen(self, article: NewsArticle, posted: bool) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO posted_articles (
                    url, title, source, published, comments, thumbnail_url,
                    first_seen_at, posted_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    article.url,
                    article.title,
                    article.source,
                    article.published,
                    article.comments,
                    article.thumbnail_url,
                    now,
                    now if posted else None,
                ),
            )

    def mark_posted(self, article: NewsArticle) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE posted_articles
                SET posted_at = COALESCE(posted_at, ?)
                WHERE url = ?
                """,
                (now, article.url),
            )


class ForexFactoryNewsScraper:
    def __init__(self, news_url: str = DEFAULT_NEWS_URL) -> None:
        self.news_url = news_url
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Cache-Control": "no-cache",
                "User-Agent": USER_AGENT,
            }
        )

    def fetch_articles(self) -> list[NewsArticle]:
        response = self.session.get(self.news_url, timeout=REQUEST_TIMEOUT_SECONDS)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")

        candidates = self._article_candidates_from_latest_news(soup)
        if not candidates:
            candidates = self._article_candidates_from_all_news_links(soup)

        articles: list[NewsArticle] = []
        seen_urls: set[str] = set()
        for link in candidates:
            article = self._parse_article(link)
            if article and article.url not in seen_urls:
                articles.append(article)
                seen_urls.add(article.url)

        return articles

    def _article_candidates_from_latest_news(self, soup: BeautifulSoup) -> list[Tag]:
        heading = self._find_heading(soup, "News / Latest Stories")
        if not heading:
            return []

        links: list[Tag] = []
        for element in heading.find_all_next():
            if self._is_heading(element):
                break
            if isinstance(element, Tag) and element.name == "a":
                href = str(element.get("href", ""))
                text = self._clean_text(element.get_text(" ", strip=True))
                if self._is_article_href(href) and text:
                    links.append(element)

        if links:
            return links

        section = self._nearest_section_container(heading)
        return self._news_links(section) if section else []

    def _article_candidates_from_all_news_links(self, soup: BeautifulSoup) -> list[Tag]:
        return self._news_links(soup)

    def _news_links(self, container: Tag | BeautifulSoup) -> list[Tag]:
        links: list[Tag] = []
        for link in container.find_all("a", href=True):
            href = str(link.get("href", ""))
            if self._is_article_href(href) and self._clean_text(link.get_text(" ", strip=True)):
                links.append(link)
        return links

    def _parse_article(self, title_link: Tag) -> NewsArticle | None:
        title = self._clean_text(title_link.get_text(" ", strip=True))
        href = str(title_link.get("href", ""))
        if not title or not self._is_article_href(href):
            return None

        article_url = self._canonical_article_url(href)
        container = self._nearest_article_container(title_link)
        metadata_text = self._metadata_text(title_link, container)

        source = self._extract_source(metadata_text, container)
        published = self._extract_published(metadata_text)
        comments = self._extract_comment_count(metadata_text)
        thumbnail_url = self._extract_thumbnail(title_link, container)

        return NewsArticle(
            title=title,
            source=source,
            published=published,
            url=article_url,
            comments=comments,
            thumbnail_url=thumbnail_url,
        )

    def _metadata_text(self, title_link: Tag, container: Tag | None) -> str:
        chunks: list[str] = []
        chunks.append(self._local_text_after_title(title_link))

        if container:
            chunks.append(container.get_text(" | ", strip=True))

        for sibling in self._following_siblings(title_link, limit=6):
            if isinstance(sibling, Tag):
                chunks.append(sibling.get_text(" | ", strip=True))
            else:
                chunks.append(str(sibling))

        return self._clean_text(" | ".join(chunks))

    def _extract_source(self, metadata_text: str, container: Tag | None) -> str:
        if container:
            for link in container.find_all("a", href=True):
                text = self._clean_text(link.get_text(" ", strip=True))
                if text.lower().startswith("from "):
                    return text[5:].strip() or "Unknown"

        match = re.search(r"\bFrom\s+([^|]+)", metadata_text, flags=re.IGNORECASE)
        if match:
            return match.group(1).strip()
        return "Unknown"

    def _extract_published(self, metadata_text: str) -> str:
        match = re.search(
            r"(\d+\s+(?:sec|secs|second|seconds|min|mins|minute|minutes|hr|hrs|hour|hours|day|days)\s+ago)",
            metadata_text,
            flags=re.IGNORECASE,
        )
        if match:
            return match.group(1).strip()

        match = re.search(r"\b(?:Today|Yesterday)\s+at\s+[^|]+", metadata_text, flags=re.IGNORECASE)
        if match:
            return match.group(0).strip()

        return "Unknown"

    def _extract_comment_count(self, metadata_text: str) -> int:
        match = re.search(r"(\d[\d,]*)\s+comments?", metadata_text, flags=re.IGNORECASE)
        if not match:
            return 0
        return int(match.group(1).replace(",", ""))

    def _extract_thumbnail(self, title_link: Tag, container: Tag | None) -> str | None:
        local_thumbnail = self._local_thumbnail_after_title(title_link)
        if local_thumbnail:
            return local_thumbnail

        search_places: Iterable[Tag] = [container, title_link.parent] if container else [title_link.parent]
        for place in search_places:
            if not isinstance(place, Tag):
                continue
            image = place.find("img")
            if not image:
                continue

            raw_url = (
                image.get("src")
                or image.get("data-src")
                or image.get("data-lazy-src")
                or image.get("data-original")
            )
            if raw_url:
                return urljoin(FOREX_FACTORY_BASE_URL, str(raw_url))

        return None

    def _find_heading(self, soup: BeautifulSoup, text: str) -> Tag | None:
        normalized_target = self._clean_text(text).lower()
        for tag in soup.find_all(re.compile(r"^h[1-6]$")):
            if self._clean_text(tag.get_text(" ", strip=True)).lower() == normalized_target:
                return tag
        return None

    def _nearest_section_container(self, heading: Tag) -> Tag | None:
        selectors = [
            "section",
            "article",
            "div[class*='news']",
            "div[class*='stories']",
            "div[class*='content']",
            "li",
        ]
        for selector in selectors:
            match = heading.find_parent(selector)
            if match:
                return match
        return heading.parent if isinstance(heading.parent, Tag) else None

    def _is_heading(self, tag: object) -> bool:
        return isinstance(tag, Tag) and bool(re.match(r"^h[1-6]$", str(tag.name)))

    def _nearest_article_container(self, link: Tag) -> Tag | None:
        selectors = [
            "article",
            "li",
            "tr",
            "div[class*='story']",
            "div[class*='news']",
            "div[class*='flex']",
            "div",
        ]
        for selector in selectors:
            match = link.find_parent(selector)
            if match and self._clean_text(match.get_text(" ", strip=True)):
                return match
        return link.parent if isinstance(link.parent, Tag) else None

    def _following_siblings(self, tag: Tag, limit: int) -> list[Tag | str]:
        siblings: list[Tag | str] = []
        current = tag.next_sibling
        while current is not None and len(siblings) < limit:
            text = current.get_text(" ", strip=True) if isinstance(current, Tag) else str(current).strip()
            if text:
                siblings.append(current)
            current = current.next_sibling
        return siblings

    def _local_text_after_title(self, title_link: Tag) -> str:
        chunks: list[str] = []
        for element in title_link.find_all_next():
            if element is title_link:
                continue
            if self._is_heading(element):
                break
            if isinstance(element, Tag) and element.name == "a":
                href = str(element.get("href", ""))
                if self._is_article_href(href):
                    break

            text = element.get_text(" ", strip=True) if isinstance(element, Tag) else ""
            text = self._clean_text(text)
            if text:
                chunks.append(text)
            if len(chunks) >= 8:
                break
        return " | ".join(chunks)

    def _local_thumbnail_after_title(self, title_link: Tag) -> str | None:
        for element in title_link.find_all_next():
            if self._is_heading(element):
                break
            if isinstance(element, Tag) and element.name == "a":
                href = str(element.get("href", ""))
                if element is not title_link and self._is_article_href(href):
                    break
            if isinstance(element, Tag) and element.name == "img":
                raw_url = (
                    element.get("src")
                    or element.get("data-src")
                    or element.get("data-lazy-src")
                    or element.get("data-original")
                )
                if raw_url:
                    return urljoin(FOREX_FACTORY_BASE_URL, str(raw_url))
        return None

    def _is_article_href(self, href: str) -> bool:
        parsed = urlparse(urljoin(FOREX_FACTORY_BASE_URL, href))
        if parsed.netloc != "www.forexfactory.com":
            return False
        return bool(re.fullmatch(r"/news/\d+-[^/#?]+/?", parsed.path))

    def _canonical_article_url(self, href: str) -> str:
        parsed = urlparse(urljoin(FOREX_FACTORY_BASE_URL, href))
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", "", ""))

    def _clean_text(self, value: str) -> str:
        return re.sub(r"\s+", " ", value).strip()


class ForexFactoryDiscordBot(discord.Client):
    def __init__(
        self,
        *,
        channel_id: int,
        poll_seconds: int,
        backfill_on_start: bool,
        scraper: ForexFactoryNewsScraper,
        store: PostedArticleStore,
    ) -> None:
        intents = discord.Intents.default()
        super().__init__(intents=intents)
        self.channel_id = channel_id
        self.poll_seconds = poll_seconds
        self.backfill_on_start = backfill_on_start
        self.scraper = scraper
        self.store = store
        self._first_poll = True
        self._poll_task: asyncio.Task[None] | None = None

    async def on_ready(self) -> None:
        logging.info("Logged in to Discord as %s", self.user)
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = asyncio.create_task(self._poll_forever())

    async def close(self) -> None:
        if self._poll_task:
            self._poll_task.cancel()
        await super().close()

    async def _poll_forever(self) -> None:
        while not self.is_closed():
            try:
                await self._poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.exception("Unexpected error during polling cycle")

            await asyncio.sleep(self.poll_seconds)

    async def _poll_once(self) -> None:
        articles = await asyncio.to_thread(self.scraper.fetch_articles)
        logging.info("Fetched %s Forex Factory news articles", len(articles))

        new_articles = [article for article in articles if not self.store.has_seen(article.url)]
        if not new_articles:
            self._first_poll = False
            return

        if self._first_poll and not self.backfill_on_start:
            for article in new_articles:
                self.store.mark_seen(article, posted=False)
            logging.info(
                "Marked %s existing articles as seen; backfill is disabled",
                len(new_articles),
            )
            self._first_poll = False
            return

        channel = await self._resolve_channel()
        for article in reversed(new_articles):
            try:
                await channel.send(embed=self._build_embed(article))
                self.store.mark_seen(article, posted=True)
                logging.info("Posted article: %s", article.title)
            except discord.HTTPException:
                logging.exception("Discord rejected article post for %s", article.url)
            except Exception:
                logging.exception("Failed to post article %s", article.url)

        self._first_poll = False

    async def _resolve_channel(self) -> discord.abc.Messageable:
        channel = self.get_channel(self.channel_id)
        if channel is None:
            channel = await self.fetch_channel(self.channel_id)

        if not isinstance(channel, discord.abc.Messageable):
            raise TypeError(f"Channel {self.channel_id} cannot receive messages")
        return channel

    def _build_embed(self, article: NewsArticle) -> discord.Embed:
        embed = discord.Embed(
            title=article.title[:256],
            url=article.url,
            color=discord.Color.blue(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="Source", value=article.source[:1024] or "Unknown", inline=True)
        embed.add_field(name="Published", value=article.published[:1024] or "Unknown", inline=True)
        embed.add_field(name="Comments", value=str(article.comments), inline=True)
        embed.set_footer(text="Forex Factory News")

        if article.thumbnail_url:
            embed.set_thumbnail(url=article.thumbnail_url)

        return embed


def configure_logging() -> None:
    log_level = os.getenv("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def read_required_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def main() -> None:
    load_dotenv()
    configure_logging()

    token = read_required_env("DISCORD_BOT_TOKEN")
    channel_id = int(read_required_env("DISCORD_CHANNEL_ID"))
    poll_seconds = int(os.getenv("POLL_SECONDS", str(DEFAULT_POLL_SECONDS)))
    database_path = os.getenv("DATABASE_PATH", "forex_factory_news.sqlite3")
    news_url = os.getenv("FOREX_FACTORY_NEWS_URL", DEFAULT_NEWS_URL)
    backfill_on_start = parse_bool(os.getenv("BACKFILL_ON_START"), default=False)

    bot = ForexFactoryDiscordBot(
        channel_id=channel_id,
        poll_seconds=poll_seconds,
        backfill_on_start=backfill_on_start,
        scraper=ForexFactoryNewsScraper(news_url),
        store=PostedArticleStore(database_path),
    )
    bot.run(token)


if __name__ == "__main__":
    main()
