# github_assistant

GitHub Actions helpers, plus the PR pipeline behind the portal's `/pr-pipeline`
page (design: `docs/superpowers/specs/2026-10-28-pr-pipeline-copilot-design.md`).

## PR pipeline: one-time setup

1. **One identity per work account.** The pipeline never runs `gh auth switch`.
   Each call uses the account's own `GH_CONFIG_DIR` if it has one, and otherwise
   the account's token from your default `gh` login (`gh auth token --user`),
   passed to that one call as `GH_TOKEN`. If you are already logged in to each
   account with `gh auth login`, there is nothing more to do. To isolate an
   account in its own config dir instead, log in once:

   ```sh
   GH_CONFIG_DIR=~/.github_assistant/gh/alice     gh auth login
   GH_CONFIG_DIR=~/.github_assistant/gh/bob gh auth login
   ```

   Repo owners map to accounts only through `OWNER_ACCOUNTS` in `accounts.py`;
   any other owner is refused.

2. **`ai/mcp/.env`:**

   | Variable | Purpose |
   |---|---|
   | `PR_PIPELINE_DATABASE_URL` | Neon **pooled** (pgBouncer) connection string |
   | `PR_PIPELINE_NTFY_TOPIC` | ntfy.sh topic; treat it as a secret |
   | `GMAIL_LOGIN`, `GMAIL_PASSWORD` | for the "email me the approval message" action |
   | `LMSTUDIO_*` / `OLLAMA_MODEL` | the local model that parses sentences (LM Studio first, Ollama fallback) |
   | `PR_PIPELINE_MERGE_WINDOW_START` / `_END` | optional; the morning approval window, default `08:40` / `09:15` |

   Tables (`pr_pipeline`, `pr_merge_tokens`, and LangGraph's `checkpoint*`) are created
   on first use.

## Morning merge approval

`2026-10-29-pr-pipeline-morning-merge-design.md`. "Merge in the morning" on a
ready PR queues a nudge for the next business-day morning window instead of
merging late at night, so the squash-merge timestamp lands in working hours.

**The scheduled job never merges.** It only pushes a notification and highlights
the row; the merge is always your own `pr_merge_preview` + `pr_merge` confirmation.
`pipeline_morning_nudge` has no access to `merge_squash` or merge tokens by
construction, and a test asserts neither is ever touched during a nudge.

## Tests

```sh
uv run pytest                                  # unit + graph tests
PR_PIPELINE_TEST_DATABASE_URL=postgresql://... uv run pytest   # adds the DB tests
```

The DB tests drop and recreate the pipeline tables: point them at a disposable
database or Neon branch, never the real one.
