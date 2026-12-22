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

## Deploy
The repo is linked to the Vercel project `medtech-moodle-mcp`, so every push to `main` deploys to production.

Repository: https://github.com/cyborgcode/medtech-moodle-mcp
