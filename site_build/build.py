"""Static product page of claude-tg-bot for vhworx.com: every language, card, news feed, sitemap.

    python -m site_build.build --out DIR [--allow-missing]

DIR gets the tree the hub's nginx serves from /var/www/sites/claude-tg-bot/current:

    claude-tg-bot/index.html                 English (x-default), https://vhworx.com/claude-tg-bot
    <code>/claude-tg-bot/index.html          every other language
    claude-tg-bot/whats-new/index.html       + uk/claude-tg-bot/whats-new/ (the news languages)
    claude-tg-bot/product.json               the card the hub shows on vhworx.com, all languages
    claude-tg-bot/news.json, news.rss        + uk/claude-tg-bot/news.rss
    sitemap-claude-tg-bot.xml
    nginx/vhworx-mount.conf                  this site's rules on vhworx.com (never served)

The output depends only on the repository: the same commit gives the same bytes (no build time;
`lastmod` is the date of the last commit that touched the page's sources).
"""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from datetime import date
from itertools import groupby
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape, quoteattr

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from site_build import news, sitetr

PRODUCT = "claude-tg-bot"
ORIGIN = "https://vhworx.com"
DEFAULT_LANG = "en"
REPO_URL = "https://github.com/vityah1/claude-tg-bot"
PRODUCT_SCHEMA = 1
RTL = frozenset({"ar", "fa", "he", "ur"})
# Texts only the news languages need (the what's-new page and its feed).
NEWS_ONLY_PREFIX = "WN_"
CARD_FEATURES = 7

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
I18N = HERE / "i18n"
NEWS_DIR = ROOT / "news"
NGINX_MOUNT = ROOT / "deploy" / "nginx" / "vhworx-mount.conf"
# Sources whose last commit dates the pages; the what's-new pages also follow news/.
PAGE_SOURCES = ("site_build",)


class BuildError(Exception):
    pass


# ── languages and texts ──────────────────────────────────────────────────────


def languages() -> list[tuple[str, str]]:
    """(code, name in its own language), English, Ukrainian and Russian only (owner, 30.12.2026)."""
    raw = json.loads((HERE / "langs.json").read_text(encoding="utf-8"))
    return [(x["code"], x["name"]) for x in raw]


def load_texts(
    codes: list[str], news_langs: tuple[str, ...], allow_missing: bool
) -> dict[str, dict]:
    """Every language's texts from the catalog of the shared translator (site_build/sitetr.py,
    skill `site-translate`); a key English has and a language lacks — or has translated from an
    older English — fails the build, so does a draft text."""
    try:
        catalog = sitetr.load(I18N, codes)
    except sitetr.CatalogError as exc:
        raise BuildError(str(exc)) from exc
    if catalog.drafts() and not allow_missing:
        raise BuildError("draft texts awaiting approval: " + ", ".join(catalog.drafts()))
    texts: dict[str, dict] = {code: sitetr.texts_for(catalog, code) for code in codes}
    problems = []
    base = texts[DEFAULT_LANG]
    if not base:
        raise BuildError("en: no texts")
    for code in codes:
        for key in base:
            if key.startswith(NEWS_ONLY_PREFIX) and code not in news_langs:
                continue
            value = texts[code].get(key)
            if isinstance(value, str) and value.strip():
                continue
            if not allow_missing:
                problems.append(f"{code}: {key}")
            texts[code][key] = base[key]
    if problems:
        raise BuildError("missing texts (or run with --allow-missing):\n  " + "\n  ".join(problems))
    return texts


# ── addresses ────────────────────────────────────────────────────────────────


def page_path(lang: str) -> str:
    return f"/{PRODUCT}" if lang == DEFAULT_LANG else f"/{lang}/{PRODUCT}"


def page_url(lang: str) -> str:
    return ORIGIN + page_path(lang)


def whats_new_url(lang: str) -> str:
    return page_url(lang) + "/whats-new"


def rss_url(lang: str) -> str:
    return page_url(lang) + "/news.rss"


def hub_url(lang: str, path: str = "") -> str:
    """A page of the vhworx.com hub in `lang` (the hub has every language at /<lang>/...)."""
    prefix = "" if lang == DEFAULT_LANG else f"/{lang}"
    return f"{ORIGIN}{prefix}/{path}"


def out_dir(lang: str) -> Path:
    return Path(page_path(lang).lstrip("/"))


# ── git dates ────────────────────────────────────────────────────────────────


def git_date(paths: tuple[str, ...]) -> str:
    """Date of the last commit touching `paths` (HEAD's when they are not committed yet)."""
    for args in (["--", *paths], []):
        try:
            out = subprocess.run(
                ["git", "-C", str(ROOT), "log", "-1", "--format=%cs", *args],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
        except (OSError, subprocess.CalledProcessError) as exc:
            raise BuildError(f"git log failed: {exc}") from exc
        if out:
            return out
    raise BuildError("no git history: lastmod cannot be dated")


# ── rendering ────────────────────────────────────────────────────────────────


def _env() -> Environment:
    return Environment(
        loader=FileSystemLoader(HERE / "templates"),
        autoescape=True,
        undefined=StrictUndefined,
        keep_trailing_newline=True,
    )


def _common(lang: str, t: dict, alternates: list[tuple[str, str]], x_default: str) -> dict:
    return {
        "lang": lang,
        "rtl": lang in RTL,
        "t": t,
        "hub_home": hub_url(lang),
        "legal": {k: hub_url(lang, k) for k in ("privacy", "terms", "refund")},
        "alternates": alternates,
        "x_default": x_default,
    }


def _ld(obj: dict) -> str:
    # `</` must not end the <script> block early.
    return json.dumps(obj, ensure_ascii=False, indent=2).replace("</", "<\\/")


def _ld_app(lang: str, t: dict) -> str:
    return _ld(
        {
            "@context": "https://schema.org",
            "@type": "SoftwareApplication",
            "name": PRODUCT,
            "url": page_url(lang),
            "inLanguage": lang,
            "applicationCategory": "DeveloperApplication",
            "operatingSystem": "Linux, WSL, macOS",
            "codeRepository": REPO_URL,
            "license": "https://opensource.org/licenses/MIT",
            "description": t["PAGE_META_DESCRIPTION"],
            "featureList": [t[f"CARD_FEATURE_{i}"] for i in range(1, CARD_FEATURES + 1)],
            "offers": {
                "@type": "Offer",
                "price": "0.00",
                "priceCurrency": "USD",
                "availability": "https://schema.org/InStock",
                "url": REPO_URL,
            },
        }
    )


def _ld_breadcrumb(lang: str) -> str:
    return _ld(
        {
            "@context": "https://schema.org",
            "@type": "BreadcrumbList",
            "itemListElement": [
                {"@type": "ListItem", "position": 1, "name": "VHWorx", "item": hub_url(lang)},
                {"@type": "ListItem", "position": 2, "name": PRODUCT, "item": page_url(lang)},
            ],
        }
    )


def render_pages(
    env: Environment, langs: list[tuple[str, str]], texts: dict, news_langs: tuple
) -> dict:
    codes = [c for c, _ in langs]
    alternates = [(c, page_url(c)) for c in codes]
    template = env.get_template("page.html")
    files = {}
    for code, _ in langs:
        t = texts[code]
        # The what's-new page exists in the news languages; the rest link to the default one.
        news_lang = code if code in news_langs else news_langs[0]
        ctx = _common(code, t, alternates, page_url(DEFAULT_LANG))
        ctx.update(
            title=t["PAGE_META_TITLE"],
            description=t["PAGE_META_DESCRIPTION"],
            canonical=page_url(code),
            container_max="1100px",
            lang_links=[(c, n, page_url(c)) for c, n in langs if c != code],
            lang_redirect=(
                {"codes": [c for c in codes if c != DEFAULT_LANG], "path": f"/{PRODUCT}"}
                if code == DEFAULT_LANG
                else None
            ),
            whats_new_url=whats_new_url(news_lang),
            rss_url=rss_url(news_lang),
            ld_app=_ld_app(code, t),
            ld_breadcrumb=_ld_breadcrumb(code),
        )
        files[out_dir(code) / "index.html"] = template.render(ctx)
    return files


def _date_formatter(t: dict) -> Callable[[date], str]:
    months = [m.strip() for m in t["WN_MONTHS"].split(",")]
    if len(months) != 12:
        raise BuildError("WN_MONTHS must list 12 month names")
    return lambda d: f"{d.day} {months[d.month - 1]} {d.year}"


def render_news(
    env: Environment,
    langs: list[tuple[str, str]],
    texts: dict,
    meta: news.Meta,
    entries: list[news.Entry],
) -> dict:
    site = [e for e in entries if e.shown_in(news.AUDIENCE_SITE)]
    days = [(d, list(items)) for d, items in groupby(site, key=lambda e: e.date)]
    names = dict(langs)
    alternates = [(c, whats_new_url(c)) for c in meta.langs]
    template = env.get_template("whats_new.html")
    files: dict[Path, str] = {}
    for code in meta.langs:
        t = texts[code]
        ctx = _common(code, t, alternates, whats_new_url(meta.langs[0]))
        ctx.update(
            title=t["WN_META_TITLE"],
            description=t["WN_META_DESCRIPTION"],
            canonical=whats_new_url(code),
            container_max="760px",
            lang_links=[(c, names[c], whats_new_url(c)) for c in meta.langs if c != code],
            lang_redirect=None,
            page_url=page_url(code),
            rss_url=rss_url(code),
            days=days,
            fmt_date=_date_formatter(t),
        )
        files[out_dir(code) / "whats-new" / "index.html"] = template.render(ctx)
        files[out_dir(code) / "news.rss"] = news.feed_rss(
            meta, entries, code, t["WN_META_TITLE"], t["WN_META_DESCRIPTION"]
        )
    files[out_dir(DEFAULT_LANG) / "news.json"] = _json(news.feed_json(meta, entries))
    return files


def product_card(langs: list[tuple[str, str]], texts: dict, meta: news.Meta) -> dict[str, Any]:
    """The card vhworx.com shows for this product, every language (schema 1 of the product
    manifest, the same shape My Assets publishes): the page in that language + the repository."""
    card = {}
    for code, _ in langs:
        t = texts[code]
        card[code] = {
            "title": t["CARD_TITLE"],
            "tagline": t["CARD_TAGLINE"],
            "about": t["CARD_ABOUT"],
            "features": [t[f"CARD_FEATURE_{i}"] for i in range(1, CARD_FEATURES + 1)],
            "links": [
                {"label": t["CARD_CTA_LEARN"], "url": page_url(code)},
                {"label": t["CARD_CTA_GITHUB"], "url": REPO_URL},
            ],
        }
    return {
        "schema": PRODUCT_SCHEMA,
        "id": PRODUCT,
        "name": meta.name,
        "icon": "🤖",  # the card icon on the vhworx.com index (as before the move)
        "icon_style": "teal",
        "url": page_url(DEFAULT_LANG),
        "card": card,
    }


def sitemap(
    langs: list[tuple[str, str]], meta: news.Meta, page_lastmod: str, news_lastmod: str
) -> str:
    codes = [c for c, _ in langs]

    def group(urls: dict[str, str], lastmod: str, x_default: str) -> list[str]:
        alts = (
            "".join(
                f'<xhtml:link rel="alternate" hreflang="{c}" href={quoteattr(u)}/>'
                for c, u in urls.items()
            )
            + f'<xhtml:link rel="alternate" hreflang="x-default" href={quoteattr(x_default)}/>'
        )
        return [
            f"<url><loc>{escape(u)}</loc><lastmod>{lastmod}</lastmod>{alts}</url>"
            for u in urls.values()
        ]

    rows = group({c: page_url(c) for c in codes}, page_lastmod, page_url(DEFAULT_LANG))
    rows += group(
        {c: whats_new_url(c) for c in meta.langs}, news_lastmod, whats_new_url(meta.langs[0])
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
        'xmlns:xhtml="http://www.w3.org/1999/xhtml">\n' + "\n".join(rows) + "\n</urlset>\n"
    )


def _json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1) + "\n"


# ── the build ────────────────────────────────────────────────────────────────


def build_files(allow_missing: bool = False, today: date | None = None) -> dict[Path, str]:
    """Every output file (relative path → text). Raises BuildError / news.NewsError."""
    meta, entries = news.load(NEWS_DIR, today=today)
    langs = languages()
    codes = [c for c, _ in langs]
    if DEFAULT_LANG not in codes or any(lang not in codes for lang in meta.langs):
        raise BuildError("news langs must be site languages, and the site must have English")
    texts = load_texts(codes, meta.langs, allow_missing)
    env = _env()
    files: dict[Path, str] = {}
    files.update(render_pages(env, langs, texts, meta.langs))
    files.update(render_news(env, langs, texts, meta, entries))
    files[out_dir(DEFAULT_LANG) / "product.json"] = _json(product_card(langs, texts, meta))
    page_lastmod = git_date(PAGE_SOURCES)
    news_lastmod = max(page_lastmod, git_date(("news",)))
    files[Path(f"sitemap-{PRODUCT}.xml")] = sitemap(langs, meta, page_lastmod, news_lastmod)
    files[Path("nginx") / "vhworx-mount.conf"] = NGINX_MOUNT.read_text(encoding="utf-8")
    return files


def expected_top_level(codes: list[str]) -> set[str]:
    """Names allowed at the top of the output (the deploy receiver checks the same shape)."""
    return {PRODUCT, f"sitemap-{PRODUCT}.xml", "nginx"} | {c for c in codes if c != DEFAULT_LANG}


def write(files: dict[Path, str], out: Path) -> None:
    """Replace `out` with exactly these files; refuses a directory holding anything else."""
    allowed = expected_top_level([c for c, _ in languages()])
    if out.exists():
        stray = sorted(p.name for p in out.iterdir() if p.name not in allowed)
        if stray:
            raise BuildError(f"{out} holds files this build did not make: {', '.join(stray[:5])}")
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".site-", dir=out.parent))
    try:
        tmp.chmod(0o755)  # mkdtemp makes it 0700; the web server must read the tree
        for rel in sorted(files):
            path = tmp / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(files[rel].encode("utf-8"))
        if out.exists():
            shutil.rmtree(out)
        tmp.rename(out)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m site_build.build", description="Build the claude-tg-bot product page."
    )
    parser.add_argument("--out", required=True, type=Path, help="output directory (replaced)")
    parser.add_argument(
        "--allow-missing", action="store_true", help="fill missing texts with English"
    )
    args = parser.parse_args(argv)
    try:
        files = build_files(allow_missing=args.allow_missing)
        write(files, args.out)
    except news.NewsError as exc:
        print("❌ news/ is invalid:\n  - " + "\n  - ".join(exc.problems), file=sys.stderr)
        return 1
    except BuildError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1
    print(f"✅ {len(files)} files → {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
