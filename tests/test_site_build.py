"""The page builder: every language, hreflang, texts, card, news feed, sitemap, determinism."""

import json
import re
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from site_build import build, news, sitetr

ROOT = Path(__file__).resolve().parents[1]
LANGS = build.languages()
CODES = [c for c, _ in LANGS]
SM = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
XHTML = "{http://www.w3.org/1999/xhtml}"


@pytest.fixture(scope="module")
def files() -> dict[Path, str]:
    return build.build_files()


def _page(files: dict[Path, str], code: str) -> str:
    return files[build.out_dir(code) / "index.html"]


def _links(html: str, rel: str) -> list[tuple[str, str]]:
    return re.findall(rf'<link rel="{rel}" hreflang="([^"]+)" href="([^"]+)">', html)


def test_language_list_is_finmans_world_list_unreduced():
    finman = ROOT.parent / "finman" / "backend" / "config" / "langs.json"
    assert len(CODES) == 54 and len(set(CODES)) == 54
    assert "en" in CODES and "uk" in CODES
    if finman.exists():  # the source of the copy, present on the owner's machine only
        world = [w["code"] for w in json.loads(finman.read_text(encoding="utf-8"))["world"]]
        assert world == CODES


def test_every_language_builds_its_own_page(files):
    def title(html: str) -> str:
        m = re.search(r"<title>(.*?)</title>", html)
        assert m
        return m.group(1)

    english = title(_page(files, "en"))
    for code in CODES:
        html = _page(files, code)
        assert f'<html lang="{code}"' in html
        assert f'<link rel="canonical" href="{build.page_url(code)}">' in html
        assert "{{" not in html and "{%" not in html
        assert html.count("<h1>") == 1
        if code != "en":
            assert title(html) != english  # translated, not English under another lang attribute
    assert '<html lang="ar" dir="rtl">' in _page(files, "ar")
    assert '<html lang="de">' in _page(files, "de")


def test_hreflang_lists_every_language_and_x_default(files):
    expected = sorted((c, build.page_url(c)) for c in CODES)
    for code in CODES:
        html = _page(files, code)
        assert sorted(_links(html, "alternate")) == sorted(
            [*expected, ("x-default", build.page_url("en"))]
        )


def test_language_links_cover_every_other_language(files):
    for code in CODES:
        html = _page(files, code)
        linked = set(re.findall(r'data-lang="([a-z]{2})"', html))
        assert linked == set(CODES) - {code}


def test_only_english_carries_the_browser_language_redirect(files):
    assert "navigator.languages" in _page(files, "en")
    assert all("navigator.languages" not in _page(files, c) for c in CODES if c != "en")


def test_header_and_footer_point_at_the_hub_in_the_same_language(files):
    de = _page(files, "de")
    assert 'href="https://vhworx.com/de/" class="logo"' in de
    assert 'href="https://vhworx.com/de/privacy"' in de
    en = _page(files, "en")
    assert 'href="https://vhworx.com/" class="logo"' in en
    assert 'href="https://vhworx.com/terms"' in en


def test_json_ld_is_valid_json_in_every_language(files):
    for code in CODES:
        blocks = re.findall(
            r'<script type="application/ld\+json">(.*?)</script>', _page(files, code), re.S
        )
        assert len(blocks) == 2
        app = json.loads(blocks[0])
        assert app["inLanguage"] == code and app["url"] == build.page_url(code)
        assert len(app["featureList"]) == build.CARD_FEATURES


def _copy_i18n(tmp_path: Path, monkeypatch) -> Path:
    i18n = tmp_path / "i18n"
    shutil.copytree(build.I18N, i18n)
    monkeypatch.setattr(build, "I18N", i18n)
    return i18n


def test_a_missing_text_fails_the_build(tmp_path, monkeypatch):
    i18n = _copy_i18n(tmp_path, monkeypatch)
    de = json.loads((i18n / "de.json").read_text(encoding="utf-8"))
    del de["PAGE_HERO_TITLE"]
    de["PAGE_REQ_1"]["t"] = "  "  # {key: {"t", "h"}} of the shared translator
    (i18n / "de.json").write_text(json.dumps(de), encoding="utf-8")
    with pytest.raises(build.BuildError) as exc:
        build.build_files()
    assert "de: PAGE_HERO_TITLE" in str(exc.value) and "de: PAGE_REQ_1" in str(exc.value)
    # --allow-missing falls back to English.
    files = build.build_files(allow_missing=True)
    en = json.loads((build.I18N / "en.json").read_text(encoding="utf-8"))
    assert en["PAGE_HERO_TITLE"] in _page(files, "de")


def test_news_only_texts_are_required_in_news_languages_only(tmp_path, monkeypatch):
    i18n = _copy_i18n(tmp_path, monkeypatch)
    uk = json.loads((i18n / "uk.json").read_text(encoding="utf-8"))
    del uk["WN_LEAD"]
    (i18n / "uk.json").write_text(json.dumps(uk), encoding="utf-8")
    with pytest.raises(build.BuildError, match="uk: WN_LEAD"):
        build.build_files()
    uk["WN_LEAD"] = "Нові можливості й зміни, спершу найновіші."
    (i18n / "uk.json").write_text(json.dumps(uk), encoding="utf-8")
    de = json.loads((i18n / "de.json").read_text(encoding="utf-8"))
    del de["WN_LEAD"]  # German has no what's-new page: its WN_ texts are not required
    (i18n / "de.json").write_text(json.dumps(de), encoding="utf-8")
    build.build_files()


def test_main_reports_a_missing_text_with_exit_code(tmp_path, monkeypatch, capsys):
    i18n = _copy_i18n(tmp_path, monkeypatch)
    (i18n / "fr.json").write_text("{}", encoding="utf-8")
    assert build.main(["--out", str(tmp_path / "out")]) == 1
    assert "fr: PAGE_META_TITLE" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_product_card_covers_every_language(files):
    card = json.loads(files[build.out_dir("en") / "product.json"])
    assert card["schema"] == 1 and card["id"] == "claude-tg-bot" and card["name"] == "claude-tg-bot"
    assert card["url"] == build.page_url("en")
    assert list(card["card"]) == CODES
    for code in CODES:
        c = card["card"][code]
        assert set(c) == {"title", "tagline", "about", "features", "links"}
        assert all(c[k].strip() for k in ("title", "tagline", "about"))
        assert len(c["features"]) == build.CARD_FEATURES and all(f.strip() for f in c["features"])
        page, repo = c["links"]
        assert page["url"] == build.page_url(code) and repo["url"] == build.REPO_URL
        assert page["label"].strip() and repo["label"].strip()


def test_news_feed_and_pages(files):
    meta, entries = news.load(build.NEWS_DIR)
    site = [e for e in entries if e.shown_in(news.AUDIENCE_SITE)]
    assert site, "the page needs at least one entry"
    feed = json.loads(files[build.out_dir("en") / "news.json"])
    assert feed["schema"] == 1 and feed["product"]["id"] == "claude-tg-bot"
    assert feed["updated"] == site[0].date.isoformat()
    assert [e["id"] for e in feed["entries"]] == [e.id for e in site]
    for e in feed["entries"]:
        assert set(e["title"]) == set(e["body"]) == set(meta.langs)
        assert e["url"].startswith(build.whats_new_url("en") + "#")
    for code in meta.langs:
        rss = ET.fromstring(files[build.out_dir(code) / "news.rss"])
        items = rss.findall("./channel/item")
        assert len(items) == len(site)
        assert rss.findtext("./channel/language") == code
        page = files[build.out_dir(code) / "whats-new" / "index.html"]
        assert f'<link rel="canonical" href="{build.whats_new_url(code)}">' in page
        for e in site:
            assert f'id="{e.id}"' in page and e.title(code).replace("'", "&#39;") in page
    # Languages without a news page link to the default one.
    assert f'href="{build.whats_new_url("en")}"' in _page(files, "de")
    assert f'href="{build.whats_new_url("uk")}"' in _page(files, "uk")


def test_news_meta_matches_the_site():
    meta, _ = news.load(build.NEWS_DIR)
    assert meta.product == build.PRODUCT and meta.url == build.page_url("en")
    assert meta.pages == {c: build.whats_new_url(c) for c in meta.langs}
    assert meta.social_allowed is False


def test_sitemap_lists_every_page_with_alternates(files):
    meta, _ = news.load(build.NEWS_DIR)
    root = ET.fromstring(files[Path("sitemap-claude-tg-bot.xml")])
    urls = root.findall(f"{SM}url")
    locs = [u.findtext(f"{SM}loc") or "" for u in urls]
    assert sorted(locs) == sorted(
        [build.page_url(c) for c in CODES] + [build.whats_new_url(c) for c in meta.langs]
    )
    for u in urls:
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", u.findtext(f"{SM}lastmod") or "")
        hreflangs = {a.get("hreflang") for a in u.findall(f"{XHTML}link")}
        assert "x-default" in hreflangs


def test_build_is_deterministic(tmp_path):
    first, second = build.build_files(), build.build_files()
    assert first == second
    build.write(first, tmp_path / "a")
    build.write(second, tmp_path / "b")
    a = {
        p.relative_to(tmp_path / "a"): p.read_bytes()
        for p in (tmp_path / "a").rglob("*")
        if p.is_file()
    }
    b = {
        p.relative_to(tmp_path / "b"): p.read_bytes()
        for p in (tmp_path / "b").rglob("*")
        if p.is_file()
    }
    assert a == b and len(a) == len(first)
    assert (tmp_path / "a").stat().st_mode & 0o777 == 0o755


def test_write_refuses_a_directory_with_foreign_files(tmp_path, files):
    out = tmp_path / "out"
    out.mkdir()
    (out / "important.txt").write_text("x")
    with pytest.raises(build.BuildError):
        build.write(files, out)
    assert (out / "important.txt").exists()


def test_every_top_level_name_is_one_the_receiver_accepts(files):
    allowed = build.expected_top_level(CODES)
    assert {p.parts[0] for p in files} <= allowed


def test_nginx_mount_lists_exactly_the_prefixed_languages():
    conf = build.NGINX_MOUNT.read_text(encoding="utf-8")
    m = re.search(r"\^/\(([a-z|]+)\)/claude-tg-bot", conf)
    assert m, "language location missing"
    assert m.group(1).split("|") == [c for c in CODES if c != "en"]
    assert "root /var/www/sites/claude-tg-bot/current;" in conf


def test_a_missing_language_file_fails_the_build(tmp_path, monkeypatch):
    i18n = _copy_i18n(tmp_path, monkeypatch)
    (i18n / "ka.json").unlink()
    with pytest.raises(build.BuildError, match="ka: PAGE_META_TITLE"):
        build.build_files()
    assert '<html lang="ka">' in _page(build.build_files(allow_missing=True), "ka")


def test_texts_are_translated_from_the_current_english():
    assert sitetr.main(["--check"], catalog=build.I18N, codes=CODES) == 0


def test_sitetr_is_the_skills_reference_verbatim():
    reference = Path.home() / ".claude" / "skills" / "site-translate" / "sitetr.py"
    if not reference.is_file():
        pytest.skip("the skill's reference copy is not on this machine")
    assert (build.HERE / "sitetr.py").read_bytes() == reference.read_bytes()


def test_no_markup_shows_as_text_in_any_language(files):
    # A text holding <code> printed without `| safe` reached the page escaped: the visitor
    # read "<code>/usage</code>" literally.
    for code in CODES:
        html = _page(files, code)
        assert "&lt;code&gt;" not in html and "&lt;/code&gt;" not in html, code
