# claude-tg-bot — SEO brief (for the periodic SEO review)

Input for the owner's periodic SEO review session. What the product can do comes only from the code and the page
texts (`site_build/i18n/en.json`, `README.md`), never from this file; here: who it is for and how people search for
it. Machine facts (origin, Search Console property, markets, seed phrases) — `seo.toml` next to this file.
This repository is public: no personal data, no private URLs, English only.

## Who it is for
- A developer who runs Claude Code on their own Linux or WSL machine and wants to keep working from the phone:
  see every session, start a new one in any project folder, answer Claude's questions and permission prompts with
  buttons — from an ordinary Telegram chat, no phone app.
- Someone on a corporate Claude account where the built-in remote channels (`--remote-control`, `--channels`, the
  official Telegram channel plugin) are switched off by an organization policy: the bot works through the official
  Claude Agent SDK and the Claude Code already installed, nothing to enable on the vendor's side.
- Someone who tried SSH or a terminal app on the phone and gave up on answering interactive dialogs there.

## User jobs → the answering page
There is one product page in English, Ukrainian and Russian (`/claude-tg-bot`, `/uk/…`, `/ru/…`) plus the what's-new page
(en, uk). Every job is answered by the product page; sections named for orientation.

| Job | How people search (examples) | Page · section |
|---|---|---|
| Control Claude Code from the phone | claude code from phone · control claude code from phone · claude code mobile · claude code vom handy steuern · claude code pelo celular · управление claude code с телефона | `/claude-tg-bot` · hero, «What you get» |
| Drive Claude Code through Telegram | claude code telegram · claude code telegram bot · claude code телеграм бот | `/claude-tg-bot` · hero, title |
| Remote control when the built-in one is off or broken | claude code remote control · claude code remote control not working | `/claude-tg-bot` · «Instead of the built-in remote control», «What it is for» |
| Answer Claude's questions and permission prompts away from the desk | claude code phone notifications · claude code permission prompt phone | `/claude-tg-bot` · «What you get» |
| Run several sessions in parallel projects | claude code multiple sessions · claude code parallel sessions | `/claude-tg-bot` · «What it is for» |

## Markets and languages
- The page exists in English, Ukrainian and Russian (`site_build/langs.json`); English is the main market (searches for Claude
  Code are mostly English, even in non-English countries — autocomplete in de/es/pt/ru/uk often returns English
  phrases). Watched markets: en-US, ru (KZ), uk-UA.
- Bing reports monthly volume only above a threshold: in Nov 2026 «claude code remote control» 33, «claude code
  remote» 10, the Telegram and phone phrases 0. Demand is visible mainly in Google autocomplete — judge by Search
  Console impressions, not by Bing volume.
- Search phrases of each language are taken from that language's autocomplete, never translated from English.

## Decisions not to revisit
- Three languages only: English, Ukrainian, Russian (owner, 30.12.2026; CLAUDE.md). Do not propose others.
- Texts other than en/uk are made only by the shared translator (`site_build/sitetr.py`), en and uk by hand.
- The page describes the product as it is now: when a capability changes, the texts change in the same commit.
- A news entry (`news/`) is only a new or changed capability a user notices — never SEO or page edits.

## Text rules
- Title: the search phrase first, the product name after it, ≤60 characters; description ≤155.
- Claims only from the code and `README.md`: Linux or WSL only (native Windows cannot work), needs Claude Code
  installed and signed in, free, MIT, runs on the user's own Claude Code subscription.

## How success is measured
- Non-brand clicks and impressions of the product's pages (Search Console, 28 days against the previous 28).
- Positions of the product page for the phrases in the table above; pages of `sitemap-claude-tg-bot.xml` in the index.
