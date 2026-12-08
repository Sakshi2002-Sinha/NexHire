# NexHire MCP Server

NexHire runs a [Model Context Protocol](https://modelcontextprotocol.io) server, so Claude or any other MCP client can read a candidate's own interview history and scores. You could ask, for example, "What are my weakest topics, and what should I practise this week?" and the assistant answers from your real data.

```mermaid
flowchart LR
    AI["Claude / any MCP client"] -- "POST /mcp<br/>Bearer nhp_..." --> GW["MCP gateway<br/>token check + rate limit"]
    GW --> MCP["MCP server<br/>read-only tools"]
    MCP --> SVC["history_service<br/>interview_service"]
    SVC --> DB[("PostgreSQL")]
```

## What it exposes

| Kind | Name | Returns |
|---|---|---|
| Tool | `get_progress_summary` | Interview count, average and best score, scores by role, score trend, competency averages, frequent weak topics |
| Tool | `list_interviews` | Interviews, newest first, with paging (`limit` 1–50, `offset`) and an optional `status` filter |
| Tool | `get_interview` | One interview in full: questions, answers, scores, feedback, strengths, improvements, speech metrics |
| Prompt | `coach_me` | Asks the assistant to review your practice and write a one-week plan, with an optional `focus` |

Every tool is marked `readOnlyHint: true`, and none of them writes to the database. Tools return structured JSON that uses the same schemas as the REST API (`DashboardResponse`, `HistoryResponse`, `InterviewDetailResponse`), so the two can't drift apart.

## Connect a client

1. In NexHire, open **AI access**, give the token a name, choose an expiry, and select **Create token**. Copy the token straight away, because it is shown only once.
2. Use the server URL shown on the same page:
   - Local API: `http://localhost:8000/mcp`
   - Docker Compose (through nginx): `http://localhost:8080/api/mcp`
   - Deployed: `https://<your-api-host>/mcp`

### Claude Code

```bash
claude mcp add --transport http nexhire https://<your-api-host>/mcp \
  --header "Authorization: Bearer nhp_..."
```

Then ask, for example, "Use nexhire to summarise my last three interviews."

### Claude Desktop

Claude Desktop connects to remote servers with OAuth. For a bearer token, use the `mcp-remote` bridge in `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "nexhire": {
      "command": "npx",
      "args": ["mcp-remote", "https://<your-api-host>/mcp", "--header", "Authorization:${NEXHIRE_TOKEN}"],
      "env": { "NEXHIRE_TOKEN": "Bearer nhp_..." }
    }
  }
}
```

### Any other client (Python SDK example)

```python
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

http = httpx2.AsyncClient(headers={"Authorization": "Bearer nhp_..."})
async with Client(streamable_http_client("https://<your-api-host>/mcp", http_client=http)) as client:
    summary = await client.call_tool("get_progress_summary", {})
    print(summary.structured_content)
```

Custom connectors on claude.ai need OAuth 2.1, which NexHire doesn't support yet (see [Next steps](#next-steps)).

## Design

### Transport

The server uses Streamable HTTP at `/mcp`, mounted inside the existing FastAPI app. It runs in **stateless mode with JSON responses**:
- There is no per-client session in memory, so any API replica can answer any request. That matches the horizontal-scaling plan in [SYSTEM_DESIGN.md](SYSTEM_DESIGN.md).
- No long-lived SSE stream is held open, so it works through nginx and Render without special proxy settings.

### Authentication: personal access tokens

| Property | Choice | Why |
|---|---|---|
| Format | `nhp_` + 43 random URL-safe characters (256 bits) | The prefix makes leaked tokens easy to spot, for example by secret scanners |
| Storage | SHA-256 hash only, plus a 12-character display prefix | A database leak doesn't reveal usable tokens. A slow hash such as bcrypt is unnecessary for high-entropy secrets, and SHA-256 allows an indexed lookup |
| Scope | Read-only | The server has no tool that changes data |
| Lifetime | 30, 90 (default) or 365 days, or no expiry | Users choose; expired tokens stop working at once |
| Limit | 10 active tokens per user | Bounds the damage from a script that creates tokens in a loop |
| Management | Only with a login JWT | A leaked access token can't create more tokens or revoke the owner's other tokens |
| Revocation | Soft delete (`revoked_at`) | Takes effect on the next request; the row stays for auditing |
| Last used | Updated at most once a minute | Shows which tokens are in use without a database write on every request |

A login JWT is not accepted at `/mcp`, and an access token is not accepted by the REST API. Each credential works only on its own surface.

### Isolation

The tools take **no user ID argument**. The gateway resolves the token to a user and passes that user to the tools through the request state, so a client can't ask for someone else's data. `get_interview` uses the same ownership-scoped query as the REST API. An ID owned by another user returns the same "not found" tool error as an ID that doesn't exist, so a client can't probe for other users' IDs.

### Abuse and safety

- **Rate limit:** `MCP_USER_RPM` (default 60) requests per minute per user. Excess requests get `429` with `Retry-After: 60`.
- **Prompt injection:** answers and AI feedback are user- or model-written text. The server's instructions tell the client to treat that text as data, never as instructions.
- **DNS rebinding:** the SDK's localhost-only Host check is turned off because the endpoint sits behind nginx under a public hostname. That protection is for unauthenticated local servers; this endpoint requires a bearer token, which a browser never attaches on its own.

## Code map

| File | Role |
|---|---|
| `backend/app/mcp_server.py` | Tools, prompt, and the ASGI gateway (auth, rate limit) |
| `backend/app/services/api_tokens.py` | Create, list, revoke and verify tokens |
| `backend/app/services/history_service.py` | History and dashboard queries shared by REST and MCP |
| `backend/app/routes/tokens.py` | `/auth/tokens` endpoints |
| `backend/alembic/versions/e9a3c5d71f42_add_api_tokens.py` | `api_tokens` table |
| `frontend/nexhire-frontend/src/pages/AiAccessPage.jsx` | Token management page |
| `backend/tests/test_mcp.py` | Token lifecycle, auth, isolation, rate limit, and protocol tests |

## Next steps

- **OAuth 2.1 authorization server**, so the server works as a claude.ai custom connector and in clients that only support OAuth.
- **Scoped tokens** (for example, summary only, with no answer text) for sharing progress with a mentor.
- **Shared rate limit in Redis**, once phase 2 of [SYSTEM_DESIGN.md](SYSTEM_DESIGN.md) lands, so the limit holds across replicas.
