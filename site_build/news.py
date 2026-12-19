"""Product news ("What's new"): one TOML file per entry in the news directory, plus `_meta.toml`.

Reference implementation of the shared format — the canonical spec and this module live in the
global skill `product-news`; every product repo keeps an identical copy. Pure stdlib, no I/O
besides reading the directory. Validate: `python -m <package>.<this module> [news dir]` (default: `news/`
at the repo root, the parent of this module's package).

A news entry is ONLY a change that adds or changes what a user can do; fixes, landing/SEO edits,
refactoring and infrastructure are never news.
"""

import json
import re
import sys
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from xml.sax.saxutils import escape

SCHEMA_VERSION = 1
META_FILE = "_meta.toml"
KINDS = ("feature", "change")
AUDIENCES = ("bot", "site", "both")
SOCIAL = ("propose", "no")
TEXT_FIELDS = ("title", "body", "where")
LIMITS = {"title": 60, "body": 240, "where": 80}
ID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-[a-z0-9]+(?:-[a-z0-9]+)*$")
# An entry dated "today" in Kyiv is still "tomorrow" for a UTC server for a few hours.
FUTURE_TOLERANCE = timedelta(days=1)

AUDIENCE_BOT = "bot"
AUDIENCE_SITE = "site"


class NewsError(Exception):
    """The news directory is malformed; `problems` lists every issue found."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Meta:
    product: str  # stable id: "worktime", "my-assets", ...
    name: str  # display name
    url: str  # product home page, absolute
    langs: tuple[str, ...]  # every entry carries all of them; langs[0] is the default
    social_allowed: bool  # False: the product has no social accounts, entries must say social = "no"
    pages: dict[str, str] = field(default_factory=dict)  # lang -> absolute URL of the public page


@dataclass(frozen=True)
class Entry:
    id: str
    date: date
    kind: str
    audience: str
    social: str
    order: int
    requires: str | None  # product feature/plan key; such entries are bot-only
    image: str | None
    texts: dict[str, dict[str, str]]  # lang -> {"title", "body", optional "where"}

    def title(self, lang: str) -> str:
        return self.texts[lang]["title"]

    def body(self, lang: str) -> str:
        return self.texts[lang]["body"]

    def where(self, lang: str) -> str:
        return self.texts[lang].get("where", "")

    def shown_in(self, audience: str) -> bool:
        if audience == AUDIENCE_SITE:
            return self.audience in (AUDIENCE_SITE, "both") and self.requires is None
        return self.audience in (AUDIENCE_BOT, "both")


def _read_toml(path: Path, problems: list[str]) -> dict | None:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        problems.append(f"{path.name}: {exc}")
        return None


def _parse_meta(raw: dict, problems: list[str]) -> Meta | None:
    missing = [k for k in ("product", "name", "url", "langs", "social_allowed") if k not in raw]
    if missing:
        problems.append(f"{META_FILE}: missing {', '.join(missing)}")
        return None
    langs = raw["langs"]
    if not isinstance(langs, list) or not langs or not all(isinstance(x, str) for x in langs):
        problems.append(f"{META_FILE}: langs must be a non-empty list of language codes")
        return None
    pages = raw.get("pages", {})
    if not isinstance(pages, dict) or any(k not in langs for k in pages):
        problems.append(f"{META_FILE}: pages must map languages from langs to URLs")
        return None
    return Meta(
        product=str(raw["product"]),
        name=str(raw["name"]),
        url=str(raw["url"]),
        langs=tuple(langs),
        social_allowed=bool(raw["social_allowed"]),
        pages={str(k): str(v) for k, v in pages.items()},
    )


def _parse_entry(path: Path, raw: dict, meta: Meta, today: date, problems: list[str]) -> Entry | None:
    name = path.stem
    before = len(problems)
    if not ID_RE.match(name):
        problems.append(f"{path.name}: file name must be YYYY-MM-DD-slug (lowercase, digits, dashes)")
    entry_date = raw.get("date")
    if not isinstance(entry_date, date) or isinstance(entry_date, datetime):
        problems.append(f"{path.name}: date must be a TOML date (date = 2026-12-19)")
        entry_date = None
    elif not name.startswith(entry_date.isoformat()):
        problems.append(f"{path.name}: file name must start with the entry date {entry_date.isoformat()}")
    elif entry_date > today + FUTURE_TOLERANCE:
        problems.append(f"{path.name}: date is in the future")
    for key, allowed in (("kind", KINDS), ("audience", AUDIENCES), ("social", SOCIAL)):
        if raw.get(key) not in allowed:
            problems.append(f"{path.name}: {key} must be one of {', '.join(allowed)}")
    if raw.get("social") == "propose" and not meta.social_allowed:
        problems.append(f'{path.name}: social must be "no" — {meta.name} has no social accounts')
    requires = raw.get("requires")
    if requires is not None and (not isinstance(requires, str) or not requires):
        problems.append(f"{path.name}: requires must be a non-empty string")
    if requires is not None and raw.get("audience") != AUDIENCE_BOT:
        problems.append(f'{path.name}: an entry with requires must have audience = "bot"')
    order = raw.get("order", 0)
    if not isinstance(order, int):
        problems.append(f"{path.name}: order must be an integer")
    image = raw.get("image")
    if image is not None and not isinstance(image, str):
        problems.append(f"{path.name}: image must be a string")
    texts: dict[str, dict[str, str]] = {}
    for lang in meta.langs:
        block = raw.get(lang)
        if not isinstance(block, dict):
            problems.append(f"{path.name}: [{lang}] block is missing")
            continue
        extra = set(block) - set(TEXT_FIELDS)
        if extra:
            problems.append(f"{path.name}: [{lang}] unknown keys {', '.join(sorted(extra))}")
        for key in ("title", "body"):
            if not isinstance(block.get(key), str) or not block[key].strip():
                problems.append(f"{path.name}: [{lang}] {key} is required")
        for key, limit in LIMITS.items():
            value = block.get(key)
            if isinstance(value, str) and len(value) > limit:
                problems.append(f"{path.name}: [{lang}] {key} is {len(value)} chars, max {limit}")
        texts[lang] = {k: str(v).strip() for k, v in block.items() if k in TEXT_FIELDS}
    unknown = set(raw) - {"date", "kind", "audience", "social", "order", "requires", "image", *meta.langs}
    if unknown:
        problems.append(f"{path.name}: unknown keys {', '.join(sorted(unknown))}")
    if len(problems) > before or entry_date is None:
        return None
    return Entry(
        id=name,
        date=entry_date,
        kind=raw["kind"],
        audience=raw["audience"],
        social=raw["social"],
        order=order,
        requires=requires,
        image=image,
        texts=texts,
    )


def load(news_dir: Path, today: date | None = None) -> tuple[Meta, list[Entry]]:
    """Read and validate the directory; entries newest first. Raises NewsError listing every problem."""
    problems: list[str] = []
    meta_raw = _read_toml(news_dir / META_FILE, problems)
    meta = _parse_meta(meta_raw, problems) if meta_raw is not None else None
    if meta is None:
        raise NewsError(problems)
    today = today or datetime.now(UTC).date()
    entries: list[Entry] = []
    for path in sorted(news_dir.glob("*.toml")):
        if path.name == META_FILE:
            continue
        raw = _read_toml(path, problems)
        if raw is None:
            continue
        entry = _parse_entry(path, raw, meta, today, problems)
        if entry is not None:
            entries.append(entry)
    if problems:
        raise NewsError(problems)
    # Newest day first; inside a day by `order`, then by id (stable).
    entries.sort(key=lambda e: (-e.date.toordinal(), e.order, e.id))
    return meta, entries


def latest(
    entries: Iterable[Entry],
    n: int,
    audience: str = AUDIENCE_BOT,
    can: Callable[[str], bool] | None = None,
) -> list[Entry]:
    """Newest `n` entries for `audience` ("bot" or "site"); `can(requires)` hides what the user lacks."""
    picked = []
    for entry in entries:
        if not entry.shown_in(audience):
            continue
        if entry.requires is not None and (can is None or not can(entry.requires)):
            continue
        picked.append(entry)
        if len(picked) == n:
            break
    return picked


def _entry_url(meta: Meta, entry: Entry, lang: str) -> str | None:
    page = meta.pages.get(lang) or meta.pages.get(meta.langs[0])
    return f"{page}#{entry.id}" if page else None


def _absolute(meta: Meta, image: str | None) -> str | None:
    if not image:
        return None
    return image if image.startswith("http") else meta.url.rstrip("/") + "/" + image.lstrip("/")


def feed_json(meta: Meta, entries: Iterable[Entry]) -> dict:
    """Public machine-readable feed (schema 1): only entries shown on the site."""
    public = [e for e in entries if e.shown_in(AUDIENCE_SITE)]
    return {
        "schema": SCHEMA_VERSION,
        "product": {
            "id": meta.product,
            "name": meta.name,
            "url": meta.url,
            "news_url": meta.pages.get(meta.langs[0]),
        },
        "updated": public[0].date.isoformat() if public else None,
        "entries": [
            {
                "id": e.id,
                "date": e.date.isoformat(),
                "kind": e.kind,
                "social": e.social,
                "url": _entry_url(meta, e, meta.langs[0]),
                "image": _absolute(meta, e.image),
                "title": {lang: e.title(lang) for lang in meta.langs},
                "body": {lang: e.body(lang) for lang in meta.langs},
            }
            for e in public
        ],
    }


def feed_rss(meta: Meta, entries: Iterable[Entry], lang: str, title: str, description: str) -> str:
    """RSS 2.0 of the site entries in one language; channel texts come from the product's locales."""
    page = meta.pages.get(lang) or meta.url
    items = []
    for e in entries:
        if not e.shown_in(AUDIENCE_SITE):
            continue
        published = datetime(e.date.year, e.date.month, e.date.day, 12, tzinfo=UTC)
        items.append(
            "<item>"
            f"<title>{escape(e.title(lang))}</title>"
            f"<link>{escape(_entry_url(meta, e, lang) or page)}</link>"
            f'<guid isPermaLink="false">{escape(meta.product)}:{escape(e.id)}</guid>'
            f"<pubDate>{format_datetime(published)}</pubDate>"
            f"<description>{escape(e.body(lang))}</description>"
            "</item>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0"><channel>'
        f"<title>{escape(title)}</title><link>{escape(page)}</link>"
        f"<description>{escape(description)}</description><language>{escape(lang)}</language>"
        + "".join(items)
        + "</channel></rss>\n"
    )


def _main(argv: list[str]) -> int:
    news_dir = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parents[1] / "news"
    try:
        meta, entries = load(news_dir)
    except NewsError as exc:
        print(f"❌ {news_dir.name}/ is invalid:")
        for problem in exc.problems:
            print(f"  - {problem}")
        return 1
    json.dumps(feed_json(meta, entries))  # the feed must serialize
    print(f"✅ {news_dir.name}/: {len(entries)} entries ({meta.name})")
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
