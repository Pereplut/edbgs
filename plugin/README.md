# Sich plugin for EDMC

Uploads a commander's journal to a Sich deployment as the game writes it, so
nobody has to remember to use the upload form (`FR-ING-05`, `FR-API-02`,
`UC-02`).

## Install

1. In EDMC: **File → Settings → Plugins → Open** — this opens the plugins
   folder.
2. Copy the `sich` directory from this repository into it.
3. Restart EDMC.
4. **File → Settings → Sich**: paste the site URL (for example
   `https://sich.example`) and an API token.

The token comes from the site: **Profile → API tokens → new token**, with the
**`ingest`** scope. It is shown once, hashed at rest, and revocable
(`FR-AUTH-08`). A `read` token will not work here, deliberately
(`FR-API-03`).

The commander must already be bound to your account — bind it on the profile
page first. A background process is not allowed to claim a commander, because
the claim is what decides whose actions the events are (`FR-AUTH-06`).

## What it does

- Takes each journal line from EDMC's own callback and batches it: **200
  lines or 30 seconds**, whichever comes first (`UC-02` step 1).
- `POST`s the batch to `/api/v1/ingest/journal-lines` and keeps it in a local
  SQLite spool until the server acknowledges it.
- If the server is unreachable, the batch stays spooled and is retried with
  jittered, capped backoff. **Nothing is lost to a server restart, a dropped
  connection, or EDMC itself being killed** — the spool is on disk before the
  first attempt, not after the first failure.
- If the token is rejected (`401`), it **stops** and says so in EDMC's main
  window rather than retrying a dead credential (`UC-02` 3a). Pasting a new
  token resumes it and replays whatever had piled up.

## What it does not do

- **It never sends anything to EDDN, Inara or anywhere else.** It talks to
  the one URL configured, and nothing else (`FR-MKT-06`, and the "Deliberately
  excluded" table in `07-OPEN-QUESTIONS.md`).
- It does not filter events. What is stored is the server's decision — the
  whitelist, the strip and the monitoring filter all live there
  (`NFR-PRIV-01`), so a parser change never needs the plugin redeployed
  (`D-07`).
- It does not upload `Market.json`. Use the upload form, or
  `POST /api/v1/ingest/market`.
- It drops beta and Legacy sessions, because `FR-ING-15` rejects them anyway.

## Layout

```
sich/
  load.py       # the only file that imports EDMC or tkinter
  batcher.py    # when a set of lines becomes a request
  spool.py      # the durable queue of unacknowledged batches
  client.py     # the request, and what a response means
  uploader.py   # retry policy over the spool
  settings.py   # URL / token / batch size, and their validation
```

Only `load.py` knows about EDMC. Everything else is plain Python with no
third-party imports, which is why the repository's own test suite can drive
the whole policy — batching, spooling, backoff, the `401` stop — without EDMC
installed (`tests/test_plugin.py`).

## Troubleshooting

The status line in EDMC's main window is the first place to look. It says
what the last attempt did, how many lines are queued, and when the next
retry is due. It never contains the token.

- *"Sich unreachable … Spooled."* — the server or the network. Nothing is
  lost; it retries.
- *"Stopped: …token is not valid…"* — the token was revoked or mistyped.
  Create a new one and paste it in; uploading resumes with the backlog.
- *"No API token configured."* — settings were saved empty.
- Nothing at all in the status line — the commander has no `FID` yet. It
  appears once the game has loaded a commander.
