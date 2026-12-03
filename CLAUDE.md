# CLAUDE.md

@AGENTS.md

## What this is

ufifeed builds private Telegram digests. A **reader** user account (Telethon) collects the channels
and groups in one chosen Telegram folder into an encrypted SQLite journal. A separate **bot**
(aiogram) delivers digests to the owner and invited subscribers, and an optional Mini App (aiohttp)
exposes briefings, the journal, sources and settings. Everything runs as one asyncio process in one
container on a home VM.

## Commands

```bash
uv sync --frozen --python 3.13
uv run ruff check .
uv run ruff format --check .
uv run pytest
uv run pytest tests/test_digest.py -k <name>
uv run ufifeed --config config/ufifeed.example.toml check
```

CLI subcommands (`src/ufifeed/cli.py`): `setup`, `auth [--qr]`, `run`, `check`, `status`,
`healthcheck`, `init-key`, `configure`, `backup`.

CI (`.github/workflows/check.yml`) also runs `docker compose config`, builds the image and runs
the config check inside it.

## Code map (`src/ufifeed/`)

- `app.py` — starts the tasks: collector, scheduler, housekeeping, delivery, heartbeat, bot
  polling, Mini App. If any critical task exits, the process exits and Docker restarts it.
- `reader.py` — folder membership, live events (the primary feed), infrequent paced catch-up,
  deletion verification, FloodWait handling, adding and muting new sources. Keep Telegram
  requests rare: polling got the account rate limited.
- `store.py` — schema, migrations, Fernet encryption, message versions, subscribers and invites,
  analysis cache, outbox.
- `digest.py` — message selection, news topics and channel profiles, one AI request per stream,
  HTML rendering, scheduled and manual runs.
- `ranking.py` — local importance scoring, story merging and selection within the input budget.
  Do not add AI calls to cover more messages; improve the ranking instead.
- `openrouter.py` + `triage.py` — optional inexpensive backend: news categorization and story
  merging, and whichever summaries `openrouter.tasks` routes to it.
- `jev.py` — optional TypeSafe decision model that replaces triage: per-post topics, pairwise
  "same event" probabilities behind a local word prefilter, unsure pairs to the OpenRouter verifier.
- `codex_provider.py` — runs Codex CLI as a sandboxed, tool-less JSON summarizer.
- `bot.py` — owner and subscriber commands, outbox delivery.
- `miniapp.py` + `web/` — HTTP API authenticated by Telegram `initData`; static frontend with no
  build step.
- `config.py` — strict Pydantic models for the TOML config and credentials.
- `timeutil.py` — UTC stamps, DST-safe schedule slots, calendar windows.
- `language.py` + `locales/` — digest labels and topic keywords.
- `healthcheck.py` — Docker probe; keep its imports to the standard library.

Data flow: reader → `messages` / `message_events` → `Digests.build` → `runs` + `outbox` →
`delivery_loop` → bot.

## Invariants

- Digests read only the local journal and never wait for Telegram history sync.
- A group summary covers what was said in its window. Older messages are background, and
  remembered sent points (encrypted `reported:*` meta, news and groups) must be forgotten with their content.
- Only history reconciliation advances a source cursor; live events just upsert.
- Deletions come from events or explicit ID verification, never from gaps in message IDs. A
  tombstone is not resurrected, and a delayed event must not overwrite a later edit.
- Protected and TTL content is redacted, including old versions. Media files are not downloaded.
- Run, outbox parts and window advancement commit atomically. If any stream fails, nothing is
  enqueued and the window stays put. Previews never advance it.
- A delivery with an uncertain outcome becomes `unknown` and is retried only on explicit request.
- Anything that changes digest inputs must invalidate pending output or be covered by
  `Store.input_signature()`.
- Only `ai_allowed` sources reach an AI backend. Message text is untrusted data; AI output is
  validated (schema, known refs, no URLs) and links are built from stored IDs.
- `Store` is synchronous and used only on the event-loop thread.
- Message bodies, details, cache and outbox payloads stay encrypted. Never log exception bodies,
  tokens or message text; log the exception type.

## Changing things

- Schema: add a transactional migration in `Store.__init__`, bump `schema_version` and the accepted
  version list (currently 4).
- AI prompt, input or output shape: the cache key in `analyze()` hashes the prompt and records;
  bump its `version` when cached results become invalid for another reason.
- New digest language: update `LANGUAGES`, add `locales/<code>.json`, and update the Mini App
  `Settings.language` type and `configure --language` choices.
- New news topic: `NewsTopic`, `TOPIC_PRIORITY`, `news_keywords.json`, `jev.TOPIC_CRITERIA`, every locale and the prompt.
- Codex upgrade: change `VERSION` and `SHA256` in `scripts/install_codex.py`, then check
  `DISABLED_FEATURES`.
- Tests use synthetic Telegram clients and fixtures from `tests/conftest.py`; no real credentials.

## VM operations

- Deploy with `./scripts/deploy.sh` (clean tree required). It ships `git archive HEAD` as `ufian`,
  builds `ufifeed:<SHA>` and restarts the app only if it was already running.
- Layout in `/home/ufian/ufifeed`: `releases/<SHA>`, `current`, `compose`, and persistent
  `state/{config,data,secrets}`. The live config is `state/config/ufifeed.toml`.
- Mini App: `https://ufifeed.ufian.com:8443/` → nginx on a public host → reverse SSH tunnel
  (`ufifeed-tunnel.service`) → VM `127.0.0.1:8082`.
- The VM runs other projects. Never restart the Docker daemon, use `down -v` or prune globally.
- Never run two processes on the same reader session or bot token. Back up before schema changes.

Read-only status:

```bash
ssh ufian@192.168.1.99 /home/ufian/ufifeed/compose ps
```

```bash
ssh ufian@192.168.1.99 /home/ufian/ufifeed/compose run --rm --interactive=false -T app status
```

## Further reading

`README.md`, `docs/architecture.md`, `docs/deployment.md`, `docs/miniapp.md`, `docs/research.md`.
