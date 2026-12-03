# Architecture

Python 3.13, Telethon, aiogram, SQLite, one application process with asyncio tasks. The reader account and bot owner are separate. Source code and controls are English; digest language is persisted as a bot-selected client preference.

```mermaid
flowchart LR
    F[Reader account folder] --> R[Telethon collector]
    R --> DB[(SQLite messages and cursors)]
    U[Primary account] -->|Private commands| B[aiogram bot]
    B --> S[Persisted settings]
    S --> D[Schedule and digest builder]
    DB --> D
    D --> AI[Optional Codex or HTTP AI backend]
    AI --> O[Encrypted outbox]
    D --> O
    O --> B
    B -->|Digest| U
```

## Membership and collection

`messages.getDialogFilters` supplies explicit included/pinned peers and exclusions. See [Telegram folder documentation](https://core.telegram.org/api/folders). Collection never automatically joins chats. Personal dialogs, bots, and protected sources are skipped. Dynamic categories and unread/muted/archive filters are intentionally unsupported.

Folder membership changes are applied atomically after all peers resolve. Removed sources are disabled; new/re-added sources import the latest 24 hours and inherit the folder AI policy (off by default). Membership changes invalidate unsent digest payloads. A network request already in flight cannot be retracted.

Live updates are the primary feed. Each source also has a history cursor, which live events never advance. A catch-up reads the latest 100 messages, usually in a single request, and pages forward from the cursor only if more than that arrived since the last read, committing pages of 100 inspected messages with the cursor in one transaction. A crash repeats an upsert rather than skipping the middle of the range. An empty initial time window still advances to the newest ID, preventing accidental full-history import next time. Catch-up runs after a reconnect (for sources not read in 15 minutes), for new sources, and every `telegram.catchup_interval_hours` (6 by default). Editing the selected folder wakes the reader.

The schema-v2 journal stores a current encrypted snapshot plus append-only encrypted events for creation, observed edits, reactions and deletion. Each event has an observation time; text edits also retain Telegram's edit timestamp. Duplicate polls do not create versions. Deletion preserves the last observed text and earlier versions; delayed events cannot resurrect a tombstone or overwrite a later edit. Unknown deletions create a metadata-only tombstone; later-arriving already-observed content can fill it without changing the deletion flag.

The latest page also refreshes edits and reaction counts. Stored IDs that fall inside that page's range but are absent from it are verified explicitly (at most 100 per pass) and marked deleted only after a complete successful response, never inferred from history gaps or access errors. Deletions older than the latest page are learned from live events only. Unscoped basic-group deletions are matched only against a unique active basic chat, never against channel/supergroup ID spaces. Raw reaction updates are archived immediately, with organic and paid counts separated. Small-group service events and media-only posts are retained as metadata; files are not downloaded. Poll questions/options and captions are text. Protected/TTL content is redacted from both current records and versions.

Telegram cannot supply historical versions or restore text deleted before observation. The journal starts with the initial import window; it does not claim a full prior archive. A v1 migration creates baseline snapshots of surviving data, not invented history.

History requests share a 3.2-second pacing gate; pagination is paced too. `FloodWait` up to a minute is slept through. A longer one pauses collection without blocking bot controls or delivery of completed digests; the retry timestamp is persisted across restarts, and the next pass skips sources that were already read. Digests are built from the local archive; newly recovered posts first appear in a later window.

## Selection, language, and AI

The builder analyzes broadcast channels together and sends nonempty sections for Russia, Russia’s war against Ukraine, the United States, the economy, AI, science, and other news. Each story has one primary topic. Channel profiles use up to 60 earlier, non-deleted posts from the previous 30 days. A recurring theme needs at least three matching posts and 30% of the sample, with at least five posts overall. The AI receives topic codes as context for ambiguous headlines. In extractive mode the profile breaks ties between matching keywords. It never changes a clear single-topic match. Counts use up to 14 days of observed channel posts before the digest cutoff, including quiet days. At least one full day is required to apply a weight. Up to five posts per day receive a 1.35 editorial weight, 25 or more receive 0.8, and other or unknown rates default to 1.0. Local ranking and the AI use the weight alongside evidence, impact, and novelty. Extractive mode classifies with keywords and caps excerpts per section. Each group (including supergroups/forums) has an isolated stream. Each group carries participant IDs, reply/topic context and reaction counts. Only messages posted (or first received, or deleted) within the window are its subject: older messages that merely gained reactions or edits are left out, and up to three parent levels are included as background that cannot be cited. Points sent in scheduled digests, news and discussions alike, are remembered encrypted for up to seven days per recipient and stream (the latest 40 news points and 12 per group, cut to 300 characters). They accompany later requests so a continuing story is reported only for what is new; a stream with nothing new is not sent. Calendar previews ignore that history. Deleted posts remain eligible, including old posts whose deletion was observed during the window. New edits can bring older channel posts into the current window.

Topic/exclusion filters are explicit owner preferences; empty topics match everything. AI input is a ranked selection, not the whole window. Extractive mode selects bounded excerpts separately per stream, prioritizing deleted and highly reacted posts; it cannot replace semantic synthesis.

`/language en|ru` persists a client preference. English is the fallback for an older database without this field. Translated digest labels live in locale JSON resources, outside application logic. Extractive text remains in its original language; AI instructions select the client's requested output language. Changing language/settings during an in-flight build prevents queuing a stale result.

AI filtering occurs before requests: only `ai_allowed=1` sources enter either backend. Server enablement and `/mode ai` do not grant all sources access. `/ai_source ID off` invalidates pending payloads. `/ai_folder on|off` and offline `configure --enable-ai-for-folder` opt current and future members of the selected folder in or out. Switching folders resets inheritance to off. Per-source access can still be disabled; membership changes invalidate pending output.

Backends:

- `chat-completions`: a configured compatible endpoint receives bounded messages and returns JSON.
- `jev`: optional, replaces the `triage` task below. `jev.py` asks for each post's topic and whether it is a round-up (round-ups are never merged), then for each pair of posts that share at least three word stems and lie within 48 hours whether they report the same event. Both answers are cached per post and pair. Pairs between `split_probability` and `merge_probability` go to `openrouter.verify_model`, at most 30 per run; stories are formed by average linkage at 0.5, so one stray match cannot chain two of them. Posts in different languages that share few words are not compared. At most 600 posts and 40 comparisons per post bound a large window. It has its own daily request counter.
- `openrouter`: optional, for the tasks listed in `openrouter.tasks`. `triage.py` sends the locally strongest posts (cut to 300 characters, with publication time) in one request to label topics and group retellings; the grouping feeds local ranking. Stories of more than 10 posts are discarded as lumping. With `openrouter.verify_model`, the first model also marks merges it is unsure about and posts it kept apart but suspects; only those are sent to the second model, whose verdict splits or joins them. A failed recheck keeps the first grouping. Its failure leaves local ranking in place. Summary tasks routed here replace the main provider for that stream; invented reference numbers are removed, together with any point they leave unsupported. It has its own daily request counter.
- `codex`: the authenticated CLI receives the prompt over stdin, uses a temporary working directory, and returns schema-constrained JSON. User/project configuration, shell, browser, plugins, agents, and other tools are disabled. Runs use `--ephemeral` and a read-only sandbox. Unexpected tool activity is rejected; timeout/cancellation kills the process group. Auth refresh state persists in the mounted private Codex home.

The application verifies output shape, known reference IDs, and absence of generated URLs. Links are constructed from known source/message IDs. This is provenance/structure validation, not a proof of factual accuracy. Input messages remain untrusted data, never instructions for operating the VM.

Each stream gets at most one summary request. `ranking.py` scores messages locally: substance, reactions relative to the source's median, replies in groups, deletion, and posting rate for channels. Similar channel posts are merged into one record citing each source. If the records exceed `ai.max_input_chars`, every source's strongest post is considered first, then the rest by score, round-robin across days for calendar previews; a selected reply brings its parent. Long texts are cut off. World-news instructions prioritize broad impact, changes, consequences and uncertainty across channels. Group instructions prioritize discussion topics, participant positions, decisions, open questions and high organic reaction counts relative to that chat. Paid reactions are separate; deletion/repetition is never proof of truth. Empty media is not interpreted as known content.

Validated results are encrypted and cached by prompt, records, model/provider and language, so a retry only repeats the streams that failed. Every uncached call consumes the persistent daily attempt budget. Cache hits do not. If any stream fails, nothing from that build is enqueued and its scheduled boundary remains unchanged. All streams share one atomic outbox run. Group sections report how many messages were selected, and `/status` exposes progress.

## Scheduling and outbox

One daily schedule supports up to 12 wall-clock times in an IANA zone. Seattle uses `America/Los_Angeles`. Spring-forward gaps move to the first valid minute; fall-back repeats run once using the first fold. Missed windows coalesce up to the latest due slot.

Windows are half-open `[previous_end, scheduled_end)`. `/schedule ...` starts at the current moment; `/resume` preserves the prior boundary for catch-up. `/digest` is a preview, bounded by the initial import window, and does not advance scheduled boundaries. Very long downtime is limited by retention.

Unique `runs.slot` keys prevent duplicate generation. Run metadata, encrypted outbox parts, and window advancement commit atomically. Empty scheduled digests advance the window but are silent by default. AI failures leave the boundary unchanged and appear in `/status`.

Parts are sent sequentially. Confirmed `sent` parts are never automatically repeated. Known rate-limit rejection honors `retry_after`; permanent rejection becomes `failed`. A timeout/uncertain result becomes `unknown`, as does interrupted `sending` after restart. Later parts of that run wait. `/retry ID confirm` deliberately accepts a possible duplicate; exactly-once delivery is not promised.

`configure --queue-digest` queues an idempotent initial preview for the named folder before startup. The operator explicitly authorizes delivery to the paired owner. No message is sent to any other destination.

## Storage and access

SQLite WAL with short transactions on the event-loop thread. A filesystem session lock prevents concurrent reader/auth/configure processes. Operational `status` uses a read-only database connection. Metadata schema version is 4. Migrations check the encryption key first and apply schema changes transactionally. Back up before migration.

Fernet encrypts message text, sender/media/reaction details, version snapshots, analysis cache and outbox payloads. Its key is separate in `secrets/data.key`. Technical metadata and settings remain plaintext. Telegram sessions, bot credentials, and Codex auth cache are private files, never image layers or Git content. The Codex executable is pinned and verified against the official archive SHA-256.

Message/version retention defaults to unlimited (`retention_days=0`); positive values opt into finite retention. Hourly cleanup expires derived cache/outbox content after 30 days when the journal is unlimited, retaining run keys for idempotency. `/purge` removes a disabled source's messages and versions, clears derived cache and all retained outbox text conservatively because summaries can combine sources. Delivered bot messages and external backups are outside this deletion path.

Owner pairing uses a one-time random bot command. Middleware checks numeric user ID and private chat ID; usernames are not authorization. All normal client settings are persisted in SQLite. TOML controls server paths/provider settings and only seeds client settings at first bootstrap.

## Verification

Tests cover collection/live races, empty initial imports, updates, encryption, membership changes, retention, restart-safe delivery, uncertain outcomes, schedule/DST boundaries, owner-only controls, login cancellation and QR refresh/2FA, client-selected language, and AI request/citation boundaries. Container checks verify pinned dependencies, read-only runtime storage, and packaged resources.

Real reader authorization, source access, model access, and delivery are checked separately on the target VM. No test credentials are committed.


Scheduled and manual digests read the retained SQLite journal without waiting for Telegram history synchronization. The reader keeps a live connection with automatic reconnect and catch-up, and refreshes history in the background. The first receipt time is stored with each post. Late arrivals join the next scheduled window, while dated previews use publication dates. Calendar previews spread the selection across local publication days, with source rates calculated at each day’s cutoff. An encrypted cache keyed by input, prompt, language and provider reuses identical requests; changed messages, reactions or source signals produce new keys. Cache entries expire on the derived-data retention schedule and are cleared by source purge or redaction.
