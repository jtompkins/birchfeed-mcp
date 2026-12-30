# birchfeed-mcp

Read-only [MCP](https://modelcontextprotocol.io) server for a [Birchfeed](https://birchfeed.app) RSS account. Speaks Birchfeed's Google Reader–compatible API (`/api/greader.php`); it never changes subscriptions or reading state.

## Tools

| Tool | Arguments | Returns |
| --- | --- | --- |
| `list_feeds` | — | Folders, subscriptions with folder names, per-feed and total unread counts |
| `unread` | `feed_id?`, `folder?`, `limit=50` (max 500) | Unread items, newest arrival first: short `id`, title, feed, url, published date, summary |
| `get_item` | `item_id` | Full sanitised article HTML (capped at 50,000 chars), metadata, read/starred flags |

There is no search tool: Birchfeed's API does not implement search, so filtering happens over the items `unread` returns.

## Setup

1. In Birchfeed: **Settings → API keys**, create a key (`bf_...`). It grants full read/write access, so store it like a password.
2. Make the key available to the server, either:
   - **Token file** (recommended; keeps the key out of client configs): put it in a private file and set `BIRCHFEED_TOKEN_FILE`:

     ```sh
     mkdir -p ~/.config/birchfeed-mcp
     ( umask 077; read -rsp 'Birchfeed API key: ' key && printf '%s\n' "$key" > ~/.config/birchfeed-mcp/token )
     ```

   - **Environment**: set `BIRCHFEED_TOKEN=bf_...` in the server's environment. `BIRCHFEED_TOKEN` wins if both are set.
3. Install and run (needs [uv](https://docs.astral.sh/uv/)):

   ```sh
   uv sync
   BIRCHFEED_TOKEN_FILE=~/.config/birchfeed-mcp/token uv run birchfeed-mcp
   ```

4. Register it with your MCP client. Example for Claude Desktop / Cursor-style config:

   ```json
   {
     "mcpServers": {
       "birchfeed": {
         "command": "uv",
         "args": ["--directory", "/absolute/path/to/birchfeed-mcp", "run", "birchfeed-mcp"],
         "env": { "BIRCHFEED_TOKEN_FILE": "~/.config/birchfeed-mcp/token" }
       }
     }
   }
   ```

`BIRCHFEED_BASE_URL` overrides the API base URL (default `https://birchfeed.app/api/greader.php`). The key authenticates via `Authorization: GoogleLogin auth=bf_...`; no `ClientLogin` round trip is needed.

## Notes

- `unread` is ordered by arrival time (when Birchfeed saw the item), matching the API's sync clock, not the article's published date.
- Starred items survive unsubscribing, but `unread` only lists currently subscribed feeds; unstarred items from an unsubscribed feed are gone.
- Token revoked or wrong → tool returns an explicit error naming `BIRCHFEED_TOKEN`.
- API limit: 300 requests/minute per IP; back off on `429`.
