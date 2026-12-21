# MedTech Moodle MCP

A read-only MCP server for MedTech Moodle (courses, materials, deadlines, assignments, grades), hosted on Vercel.

## Endpoints
- `/mcp`: MCP endpoint (needs `Authorization: Bearer <CONNECTOR_KEY>`)
- `/` or `/health`: health check
- `/file/<name>?u=&e=&s=`: signed, 1-hour download links made by the `get_file_link` tool

## Environment variables (set in Vercel, never commit them)
- `MOODLE_TOKEN`: Moodle mobile web service token
- `CONNECTOR_KEY`: bearer key the connector sends
- `MOODLE_TZ` (optional): defaults to `Africa/Tunis`
- `PUBLIC_HOST` (optional): host used in download links

## Deploy
The repo is linked to the Vercel project `medtech-moodle-mcp`, so every push to `main` deploys to production.

Repository: https://github.com/cyborgcode/medtech-moodle-mcp
