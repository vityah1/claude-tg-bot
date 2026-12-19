"""Site texts in every language, translated before the commit — one shared translator for every product site.

Reference copy: ~/.claude/skills/site-translate/sitetr.py (skill `site-translate`). Every repo keeps a VERBATIM copy;
a change goes here first (then `ruff format --line-length 120`), then into every copy. Standard library only.

    python -m <pkg>.sitetr CATALOG_DIR                  translate what any language lacks (missing or stale)
    python -m <pkg>.sitetr CATALOG_DIR --check          compare only (pre-commit / CI): exit 1 when a language is behind
    python -m <pkg>.sitetr CATALOG_DIR --dry-run        show what would be sent, call nothing
    python -m <pkg>.sitetr CATALOG_DIR --lang de fr     only these languages
    python -m <pkg>.sitetr CATALOG_DIR --force 'KEY_*'  translate the matching keys again

The catalog directory:
    _catalog.json   {"site": "the My Assets page on vhworx.com", "about": "what the product is, for the translator",
                     "langs": "../langs.json" (relative to the catalog: a JSON list of {"code": …} or of codes)
                              or the list itself,
                     "keep": [names kept as they are], "rules": [extra rules for the translator],
                     "forbidden": [regex, case-insensitive] or {"file": "relative.json", "key": "name"}}
    _keys.json      {key: {"context": where the text is shown (+ instructions), "draft": true while not approved}}
    en.json, uk.json  {key: text} — written by hand
    <code>.json     every other language, made here: {key: {"t": text, "h": source hash}}; h = source_hash(en, context)
                    (the same function as FinMan's), so a changed English text or context makes the translation stale
    glossary/<code>.json  {"language": "German", "register": "how to address the reader", "terms": ["x → y", …]}

Who translates: Claude Haiku through the Claude Code subscription (`claude -p`, no tools, the same model as FinMan's
./tr), with the language's glossary and, next to every English text, the author's Ukrainian one. Draft keys are not
translated (a production build refuses them anyway). Every reply is checked (the same keys, the same {placeholders}
and HTML tags, nothing empty, no forbidden word) and a rejected text is asked for once more in a smaller batch. The
subscription windows are read from every reply: the run stops at STOP_AT and continues from there next time. Files
are written after every batch, atomically. One run per catalog at a time (a lock in /tmp).

Exit codes: 0 done / nothing to do, 1 `--check` found a language behind, 2 stopped with texts left, 3 another run
holds the lock.
"""

from __future__ import annotations

import argparse
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MODEL = "claude-haiku-5-5"  # the same model FinMan's ./tr uses (locales/repo_translations.REPO_AI_MODEL)
STOP_AT = float(os.environ.get("SITETR_STOP_AT", "0.70"))
WEEK_STOP_AT = float(os.environ.get("SITETR_WEEK_STOP_AT", "0.80"))
MAX_KEYS, MAX_CHARS = 40, 7000
HANDWRITTEN = ("en", "uk")
PLACEHOLDER = re.compile(r"\{\w+\}")
HTML_TAG = re.compile(r"</?(?:b|i|u|s|a|code|pre|strong|em|br|span|div|p|ul|ol|li|h[1-6])\b[^>]*>", re.I)

SYSTEM = (
    "You localize {site} for native speakers of {language}.\n\n"
    "{about}\n\n"
    "Write every string the way a good website made in a {language}-speaking country would word it — never a "
    "word-for-word rendering of the English.\n\n"
    "Rules:\n"
    "1. {register}\n"
    "2. Each item carries `en` (the source), `uk` (the same text written by the author in Ukrainian — use it to "
    "resolve what an ambiguous English word means; when en and uk differ in meaning, follow en) and `context` (where "
    "the string is shown, sometimes with instructions for you).\n"
    "3. Keep {{placeholders}}, HTML tags, emojis, numbers, URLs, e-mail addresses and these names exactly as they "
    "are: {keep}.\n"
    "4. Legal texts stay precise and formal; buttons stay short.\n"
    "5. Search titles and descriptions (context mentions SEO, meta, <title>): keep within the stated length.\n"
    "6. Never add prices, «free», trials or subscriptions that the source does not mention.\n"
    "{rules}\n"
    "Glossary ({language}):\n{glossary}\n\n"
    'Return ONLY a JSON object {{"KEY": "translation"}} with every key of the request — no explanation, no markdown.'
)


class CatalogError(Exception):
    """The catalog directory is not usable (no _catalog.json, no language list, a broken file)."""


def source_hash(en: str, context: str | None) -> str:
    """Fingerprint of everything a translator reads for one key — the same function as FinMan's, so translations
    made there stay valid here."""
    payload = f"{en}\x1f{context or ''}".encode()
    return hashlib.blake2b(payload, digest_size=8).hexdigest()


@dataclass(frozen=True)
class Key:
    key: str
    context: str
    draft: bool
    en: str
    uk: str

    @property
    def src(self) -> str:
        return source_hash(self.en, self.context)


@dataclass
class Catalog:
    keys: dict[str, Key]
    texts: dict[str, dict[str, str]]  # lang -> key -> text (current translations only)
    stale: dict[str, list[str]] = field(default_factory=dict)  # lang -> keys translated from an older English
    codes: list[str] = field(default_factory=list)  # every language of the site, in its order
    directory: Path | None = None
    settings: dict[str, Any] = field(default_factory=dict)  # _catalog.json

    def missing(self, lang: str) -> list[str]:
        have = self.texts.get(lang, {})
        return sorted(k for k in self.keys if k not in have)

    def drafts(self) -> list[str]:
        return sorted(k for k, v in self.keys.items() if v.draft)

    def translated_langs(self) -> list[str]:
        return [c for c in self.codes if c not in HANDWRITTEN]


def _read(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise CatalogError(f"{path}: not valid JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise CatalogError(f"{path}: must hold a JSON object")
    return data


def _codes(base: Path, settings: dict[str, Any]) -> list[str]:
    spec = settings.get("langs")
    if isinstance(spec, str):
        path = (base / spec).resolve()
        try:
            spec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CatalogError(f"{base}/_catalog.json: langs file {path} is unreadable ({exc})") from exc
    if not isinstance(spec, list) or not spec:
        raise CatalogError(f"{base}/_catalog.json: «langs» must be a language list or a path to one")
    codes = [str(x["code"]) if isinstance(x, dict) else str(x) for x in spec]
    missing = [c for c in HANDWRITTEN if c not in codes]
    if missing:
        raise CatalogError(f"{base}: the language list lacks {', '.join(missing)}")
    return codes


def load(directory: Path, codes: list[str] | None = None) -> Catalog:
    """Every key with its English and Ukrainian, and the current translation of every language. `codes` overrides
    the language list of _catalog.json (a repo that keeps its list elsewhere passes it)."""
    base = Path(directory)
    settings = _read(base / "_catalog.json")
    codes = list(codes) if codes is not None else _codes(base, settings)
    registry = _read(base / "_keys.json")
    en, uk = _read(base / "en.json"), _read(base / "uk.json")
    keys = {
        k: Key(k, str(meta.get("context", "")), bool(meta.get("draft", False)), str(en.get(k, "")), str(uk.get(k, "")))
        for k, meta in registry.items()
    }
    texts: dict[str, dict[str, str]] = {}
    stale: dict[str, list[str]] = {}
    for code in codes:
        if code in HANDWRITTEN:
            source = en if code == "en" else uk
            texts[code] = {k: v for k, v in source.items() if k in keys and isinstance(v, str) and v.strip()}
            continue
        good: dict[str, str] = {}
        for k, row in _read(base / f"{code}.json").items():
            if k not in keys or not isinstance(row, dict) or not str(row.get("t", "")).strip():
                continue
            if row.get("h") != keys[k].src:
                stale.setdefault(code, []).append(k)
                continue
            good[k] = str(row["t"])
        texts[code] = good
    return Catalog(keys=keys, texts=texts, stale=stale, codes=codes, directory=base, settings=settings)


def problems(cat: Catalog, *, allow_drafts: bool = False) -> list[str]:
    """Why a production build must not run: keys missing (or stale) in a language, unapproved drafts."""
    out = []
    for code in cat.codes:
        missing = cat.missing(code)
        if missing:
            shown = ", ".join(missing[:6]) + (f" … (+{len(missing) - 6})" if len(missing) > 6 else "")
            stale = len(set(missing) & set(cat.stale.get(code, [])))
            note = f" ({stale} stale)" if stale else ""
            out.append(f"{code}: {len(missing)} keys missing{note}: {shown}")
    if not allow_drafts:
        out += [f"draft text awaiting the owner's approval: {k}" for k in cat.drafts()]
    return out


def texts_for(cat: Catalog, lang: str, *, fallback: bool = False) -> dict[str, str]:
    """The texts of a page; with `fallback` (local preview only) a missing key shows the English text."""
    own = cat.texts.get(lang, {})
    if not fallback:
        return dict(own)
    return {**cat.texts.get("en", {}), **own}


# ---- translation ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Reply:
    texts: dict[str, str]
    error: str = ""
    five_hour: float | None = None
    seven_day: float | None = None
    limit_status: str = ""


def _dir(cat: Catalog) -> Path:
    if cat.directory is None:
        raise CatalogError("the catalog was not loaded from a directory")
    return cat.directory


def read_lang(cat: Catalog, lang: str) -> dict[str, dict[str, str]]:
    data = _read(_dir(cat) / f"{lang}.json")
    return {k: {"t": str(v.get("t", "")), "h": str(v.get("h", ""))} for k, v in data.items() if isinstance(v, dict)}


def write_lang(cat: Catalog, lang: str, rows: dict[str, dict[str, str]]) -> None:
    path = _dir(cat) / f"{lang}.json"
    data = {k: {"h": v["h"], "t": v["t"]} for k, v in sorted(rows.items())}
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def wanted(cat: Catalog) -> dict[str, Key]:
    """Keys that every translated language must carry: approved (not draft), with an English text."""
    return {k: v for k, v in cat.keys.items() if not v.draft and v.en.strip()}


def todo_for(cat: Catalog, lang: str, forced: list[str]) -> list[Key]:
    rows = read_lang(cat, lang)
    out = []
    for key, item in sorted(wanted(cat).items()):
        row = rows.get(key)
        stale = row is None or row.get("h") != item.src or not row.get("t", "").strip()
        if stale or any(fnmatch.fnmatchcase(key, p) for p in forced):
            out.append(item)
    return out


def make_batches(items: list[Key], max_keys: int = MAX_KEYS) -> list[list[Key]]:
    """Related keys together (the first segments of the key), packed up to max_keys / MAX_CHARS."""

    def group(item: Key) -> str:
        return "_".join(item.key.split("_")[:4])

    out: list[list[Key]] = []
    current: list[Key] = []
    size = 0
    for item in sorted(items, key=lambda i: i.key):
        weight = len(item.en) + len(item.uk) + len(item.context)
        full = len(current) >= max_keys or size + weight > MAX_CHARS
        new_group = bool(current) and group(item) != group(current[-1]) and len(current) >= max_keys // 2
        if current and (full or new_group):
            out.append(current)
            current, size = [], 0
        current.append(item)
        size += weight
    if current:
        out.append(current)
    return out


def parse_reply(text: str) -> dict[str, str]:
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    if not starts:
        return {}
    try:
        data, _ = json.JSONDecoder().raw_decode(text[min(starts) :])
    except ValueError:
        return {}
    if isinstance(data, dict) and len(data) == 1 and isinstance(next(iter(data.values())), dict):
        data = next(iter(data.values()))
    if isinstance(data, dict):
        return {str(k): v for k, v in data.items() if isinstance(v, str)}
    return {}


def _tags(text: str) -> list[str]:
    return sorted(m.group(0).split()[0].strip("<>/").lower() for m in HTML_TAG.finditer(text))


def forbidden_patterns(cat: Catalog) -> list[re.Pattern[str]]:
    """Words no translation may contain (_catalog.json «forbidden»: a list, or {"file", "key"} of a shared list)."""
    spec = cat.settings.get("forbidden") or []
    if isinstance(spec, dict):
        path = (_dir(cat) / str(spec["file"])).resolve()
        spec = json.loads(path.read_text(encoding="utf-8"))[str(spec["key"])]
    return [re.compile(str(p), re.IGNORECASE) for p in spec]


def accepted(batch: list[Key], texts: dict[str, str], forbidden: list[re.Pattern[str]] | None = None) -> dict[str, str]:
    """Translations that may be stored: non-empty, with exactly the source's {placeholders} and HTML tags, and no
    forbidden word."""
    good = {}
    for item in batch:
        value = texts.get(item.key)
        if not isinstance(value, str) or not value.strip():
            continue
        value = value.strip()
        if sorted(PLACEHOLDER.findall(value)) != sorted(PLACEHOLDER.findall(item.en)):
            continue
        if _tags(value) != _tags(item.en):
            continue
        if any(p.search(value) for p in forbidden or []):
            continue
        good[item.key] = value
    return good


def system_prompt(cat: Catalog, lang: str) -> tuple[str, str]:
    path = _dir(cat) / "glossary" / f"{lang}.json"
    if not path.is_file():
        raise SystemExit(f"❌ no glossary for «{lang}»: write {path} first (language, register, terms)")
    recipe = json.loads(path.read_text(encoding="utf-8"))
    glossary = "\n".join(f"- {line}" for line in recipe.get("terms", [])) or "- (none)"
    settings = cat.settings
    extra = [str(r) for r in settings.get("rules", [])]
    rules = "".join(f"{n}. {r}\n" for n, r in enumerate(extra, start=7))
    return recipe["language"], SYSTEM.format(
        site=settings.get("site", "a website"),
        about=settings.get("about", ""),
        language=recipe["language"],
        register=recipe["register"],
        keep=", ".join(settings.get("keep", [])) or "(none)",
        rules=rules,
        glossary=glossary,
    )


def payload(language: str, batch: list[Key]) -> str:
    items = [{"key": i.key, "context": i.context, "en": i.en, "uk": i.uk} for i in batch]
    return f"Translate these strings into {language}.\n\n" + json.dumps(items, ensure_ascii=False)


def ask_claude(system_file: Path, language: str, batch: list[Key]) -> Reply:
    command = [
        "claude",
        "-p",
        "--model",
        MODEL,
        "--system-prompt-file",
        str(system_file),
        "--tools",
        "",
        "--strict-mcp-config",
        "--setting-sources",
        "",
        "--no-session-persistence",
        "--output-format",
        "json",
    ]
    try:
        proc = subprocess.run(
            command,
            input=payload(language, batch),
            capture_output=True,
            text=True,
            timeout=900,
            cwd="/tmp",
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Reply({}, error=f"{type(exc).__name__}: {exc}"[:300])
    try:
        events = json.loads(proc.stdout)
    except ValueError:
        return Reply({}, error=(proc.stderr or proc.stdout or "empty reply")[:300])
    events = events if isinstance(events, list) else [events]
    result = next((e for e in events if isinstance(e, dict) and e.get("type") == "result"), None)
    limit = next(
        (e.get("rate_limit_info") or {} for e in events if isinstance(e, dict) and e.get("type") == "rate_limit_event"),
        {},
    )
    windows = limit.get("unifiedWindows") or {}
    five, seven = (
        (windows.get("five_hour") or {}).get("utilization"),
        (windows.get("seven_day") or {}).get("utilization"),
    )
    status = str(limit.get("status") or "")
    if result is None or result.get("is_error"):
        error = str((result or {}).get("result") or proc.stderr or "no result")[:300]
        return Reply({}, error=error, five_hour=five, seven_day=seven, limit_status=status)
    return Reply(parse_reply(str(result.get("result") or "")), five_hour=five, seven_day=seven, limit_status=status)


def stop_reason(reply: Reply) -> str:
    if reply.error:
        return f"the call failed: {reply.error}"
    if reply.seven_day is not None and reply.seven_day >= WEEK_STOP_AT:
        return f"the weekly window is {reply.seven_day:.0%} used"
    if reply.limit_status not in ("", "allowed", "allowed_warning"):
        return f"the subscription limit answered «{reply.limit_status}»"
    if reply.five_hour is not None and reply.five_hour >= STOP_AT:
        return f"the five-hour window is {reply.five_hour:.0%} used"
    return ""


def translate(cat: Catalog, langs: list[str], forced: list[str], workers: int) -> tuple[int, str]:
    """Translate every language's missing texts, batches of all languages in parallel. (texts left, stop reason)."""
    need = wanted(cat)
    rows: dict[str, dict[str, dict[str, str]]] = {}
    queue: list[tuple[str, list[Key]]] = []
    for lang in langs:
        rows[lang] = {k: v for k, v in read_lang(cat, lang).items() if k in need}  # removed keys pruned
        todo = todo_for(cat, lang, forced)
        if not todo:
            write_lang(cat, lang, rows[lang])
            continue
        batches = make_batches(todo)
        print(f"{lang}: {len(todo)} texts in {len(batches)} batches", flush=True)
        queue += [(lang, b) for b in batches]
    if not queue:
        return 0, ""
    if shutil.which("claude") is None:
        raise SystemExit("❌ the `claude` command is not on PATH: translations are made through Claude Code")
    forbidden = forbidden_patterns(cat)
    tag = hashlib.blake2b(str(_dir(cat).resolve()).encode(), digest_size=4).hexdigest()
    systems: dict[str, tuple[str, Path]] = {}
    for lang in {lang for lang, _ in queue}:
        language, text = system_prompt(cat, lang)
        path = Path(f"/tmp/sitetr_system_{tag}_{lang}_{os.getpid()}.txt")
        path.write_text(text, encoding="utf-8")
        systems[lang] = (language, path)
    retried: set[tuple[str, str]] = set()
    stop = ""
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            running: dict[Future[Reply], tuple[str, list[Key]]] = {}
            while queue or running:
                while queue and not stop and len(running) < workers:
                    lang, batch = queue.pop(0)
                    language, system_file = systems[lang]
                    running[pool.submit(ask_claude, system_file, language, batch)] = (lang, batch)
                if not running:
                    break
                future = next(as_completed(running))
                lang, batch = running.pop(future)
                reply = future.result()
                good = accepted(batch, reply.texts, forbidden)
                for item in batch:
                    if item.key in good:
                        rows[lang][item.key] = {"t": good[item.key], "h": item.src}
                write_lang(cat, lang, rows[lang])
                again = [i for i in batch if i.key not in good and (lang, i.key) not in retried]
                retried.update((lang, i.key) for i in again)
                if again and not reply.error:
                    queue = [(lang, b) for b in make_batches(again, max_keys=max(4, len(batch) // 2))] + queue
                stop = stop or stop_reason(reply)
                print(
                    f"{lang}: {len(good)}/{len(batch)} stored" + (f" — {reply.error}" if reply.error else ""),
                    flush=True,
                )
    finally:
        for _, path in systems.values():
            path.unlink(missing_ok=True)
    fresh = load(_dir(cat), cat.codes)
    left = sum(len(todo_for(fresh, lang, [])) for lang in langs)
    return left, stop


def cmd_check(cat: Catalog) -> int:
    need = wanted(cat)
    behind = 0
    for name in HANDWRITTEN:
        empty = [k for k in need if not (cat.keys[k].en if name == "en" else cat.keys[k].uk).strip()]
        if empty:
            behind += 1
            print(f"❌ {name}.json: {len(empty)} keys without text: {', '.join(empty[:5])}")
    extra_hand = sorted(set(_read(_dir(cat) / "en.json")) - set(cat.keys))
    if extra_hand:
        behind += 1
        print(f"❌ en.json: {len(extra_hand)} keys not in _keys.json: {', '.join(extra_hand[:5])}")
    forbidden = forbidden_patterns(cat)
    for lang in cat.translated_langs():
        rows = read_lang(cat, lang)
        todo = todo_for(cat, lang, [])
        extra = sorted(set(rows) - set(need))
        banned = sorted(k for k, row in rows.items() if any(p.search(row["t"]) for p in forbidden))
        if todo or extra or banned:
            behind += 1
            parts = [
                f"{len(todo)} not translated or stale" if todo else "",
                f"{len(extra)} of removed keys" if extra else "",
                f"forbidden word in {', '.join(banned[:4])}" if banned else "",
            ]
            shown = f" — {', '.join(i.key for i in todo[:4])}" if todo else ""
            print(f"❌ {lang}: " + "; ".join(p for p in parts if p) + shown)
    drafts = cat.drafts()
    if drafts:
        print(f"• {len(drafts)} draft keys wait for the owner's approval (not translated): " + ", ".join(drafts))
    if behind:
        print(f"   Texts changed without their translations: run sitetr on {_dir(cat)} and commit the catalog.")
        return 1
    return 0


def cmd_dry_run(cat: Catalog, langs: list[str], forced: list[str]) -> int:
    total = 0
    for lang in langs:
        todo = todo_for(cat, lang, forced)
        if not todo:
            continue
        batches = make_batches(todo)
        total += len(todo)
        language, _ = system_prompt(cat, lang)
        shown = "; ".join(f"[{len(b)}] {b[0].key}…" for b in batches)
        print(f"{lang} ({language}): {len(todo)} texts in {len(batches)} batches — {shown}")
    print(f"dry run: {total} texts would be sent to `claude -p --model {MODEL}` (nothing was called)")
    return 0


def main(argv: list[str] | None = None, *, catalog: Path | None = None, codes: list[str] | None = None) -> int:
    """CLI; a repo wrapper may pass its catalog directory and language list (then CATALOG_DIR is optional)."""
    ap = argparse.ArgumentParser(description="Translate site texts before the commit (Claude Haiku, subscription)")
    ap.add_argument("catalog", nargs="?" if catalog else None, type=Path, default=catalog, help="catalog directory")
    ap.add_argument("--check", action="store_true", help="compare only: exit 1 when a language is behind")
    ap.add_argument("--dry-run", action="store_true", help="show what would be sent, call nothing")
    ap.add_argument("--lang", nargs="+", default=[], help="only these languages")
    ap.add_argument("--force", nargs="+", default=[], metavar="KEY_PATTERN", help="translate matching keys again")
    ap.add_argument("--workers", type=int, default=4, help="parallel claude calls")
    args = ap.parse_args(argv)
    try:
        cat = load(args.catalog, codes)
    except CatalogError as exc:
        print(f"❌ {exc}")
        return 1
    if args.check:
        return cmd_check(cat)
    langs = args.lang or cat.translated_langs()
    unknown = sorted(set(langs) - set(cat.translated_langs()))
    if unknown:
        raise SystemExit(f"❌ not a translated language of this catalog: {', '.join(unknown)}")
    if args.dry_run:
        return cmd_dry_run(cat, langs, args.force)
    tag = hashlib.blake2b(str(Path(args.catalog).resolve()).encode(), digest_size=6).hexdigest()
    with Path(f"/tmp/sitetr_{tag}.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another sitetr run is translating this catalog — wait for it to finish")
            return 3
        left, stop = translate(cat, langs, args.force, args.workers)
    if stop:
        print(f"⚠️  stopped ({stop}) with {left} texts left — run again later, it continues where it stopped")
        return 2
    if left:
        print(f"⚠️  {left} texts are still not translated — run again")
        return 2
    print("✅ every language is up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main())
