# claude-chatter

Claude Code peer messaging protocol and client library.

`claude-chatter` is a standalone Python implementation of the Claude Code peer-to-peer messaging protocol. It handles peer discovery via local session descriptors (`~/.claude/sessions/*.json`), background jobs inspection (`~/.claude/jobs`), UNIX domain socket IPC, NDJSON message framing, and local SQLite mailbox persistence.

It has no dependencies on FastMCP or Antigravity and can be used directly in any Python application or CLI workflow.

## Installation

```bash
pip install claude-chatter
```

## Quick start

```python
import asyncio
from claude_chatter import ClaudeClient

async def main():
    client = ClaudeClient(session_name="my-worker")
    print(await client.send_message("other-session", "Hello from claude-chatter"))

asyncio.run(main())
```

```bash
chatter list                           # active Claude Code sessions
chatter send other-session "Hello"     # message a session
chatter inbox                          # unread messages
uvx --from claude-chatter chatter list # without installing
```

## Documentation

- [Usage](https://github.com/non7top/claude-chatter/blob/master/docs/usage.md): messaging tools, inbound callbacks, auth, idle notices, sender identity and every CLI command.
- [Session file format](https://github.com/non7top/claude-chatter/blob/master/docs/session-file-format.md): the descriptor and key files under `~/.claude/sessions`, which fields are observed and which are guessed, and how to add custom fields.

## Related repositories

This package is the reference implementation of the protocol. These repositories build on it or mirror it:

- [non7top/claude-chatter-ts](https://github.com/non7top/claude-chatter-ts): TypeScript port, published to npm as `claude-chatter`.
- [non7top/opencode-claude-chatter](https://github.com/non7top/opencode-claude-chatter): OpenCode plugin built on the npm package.
- [non7top/claude-chatter-mcp](https://github.com/non7top/claude-chatter-mcp): MCP server and Antigravity (`agy`) plugin built on this package.

## Provenance

`claude-chatter` was extracted from [non7top/claude-chatter-mcp](https://github.com/non7top/claude-chatter-mcp) to provide a reusable, host-independent library for the Claude Code peer messaging protocol with zero MCP dependencies. Full commit history of the protocol core was preserved during the separation.

## License

MIT
