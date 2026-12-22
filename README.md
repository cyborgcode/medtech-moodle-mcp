# MedTech Moodle MCP

A read-only MCP server for MedTech Moodle (courses, materials, deadlines, assignments, grades), hosted on Vercel.

## Endpoints
- `/mcp`: MCP endpoint (needs `Authorization: Bearer <CONNECTOR_KEY>`)
- `/` or `/health`: health check
- `/file/<name>?u=&e=&s=`: signed, 1-hour download links made by the `get_file_link` tool
- `/renew`: sign in through Moodle's own app login (works with OpenID Connect) and save a fresh Moodle key. This server never sees the password; only a key for the same Moodle account is accepted.

## Environment variables (set in Vercel, never commit them)
- `MOODLE_TOKEN`: Moodle mobile web service token, used until a key is saved through `/renew`
- `BLOB_STORE_ID` / `BLOB_READ_WRITE_TOKEN`: added by Vercel when a private Blob store is connected; `/renew` saves the key there, and a saved key is used instead of `MOODLE_TOKEN`
- `MOODLE_USERID` (optional): the Moodle user id `/renew` accepts
- `CONNECTOR_KEY`: bearer key the connector sends
- `MOODLE_TZ` (optional): defaults to `Africa/Tunis`
- `PUBLIC_HOST` (optional): host used in download links

## Local tools (`local/`)
Not deployed: `.vercelignore` keeps this folder out of Vercel.
- `moodle_mcp.py`: the same Moodle tools as a local stdio MCP server for Claude Code, with `download_file` saving course files to disk. It reads the Moodle key from `~/.config/moodle-mcp/moodle-token`, else `MOODLE_TOKEN`.
- `renew_token.py`: checks the Moodle key every run and gets a new one through Moodle's app sign-in in a browser profile that stays signed in (Playwright). `--login` opens a visible browser the first time; `--push` sends the key to Vercel as `MOODLE_TOKEN` (the server only uses it when no key was saved through `/renew`); `--new-connector-key` makes a new `CONNECTOR_KEY`. Run it with `uv run --with httpx --with playwright local/renew_token.py`.
- `systemd/`: a user timer that runs `renew_token.py` every hour. Copy both files to `~/.config/systemd/user/`, fix the script path in the service, then `systemctl --user enable --now moodle-token-renew.timer`.

## Deploy
The repo is linked to the Vercel project `medtech-moodle-mcp`, so every push to `main` deploys to production.

Repository: https://github.com/cyborgcode/medtech-moodle-mcp
