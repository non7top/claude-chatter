# claude-chatter

Python library and CLI for Claude Code peer messaging (session descriptors under `~/.claude/sessions`, UNIX socket IPC, SQLite mailbox), published to PyPI as `claude-chatter`. It is the reference implementation of the protocol: the sister repos below follow it, never the other way round. The README is for users of the package; process for contributors and agents lives here.

## Sister repositories

All public. They depend on or mirror this package, so a change here can need a matching change there.

| Repository | Relation | Agent value it should write |
|---|---|---|
| `non7top/claude-chatter-ts` | TypeScript port, published to npm as `claude-chatter`. Mirrors each module one-to-one. | `claude-chatter` (its default) |
| `non7top/opencode-claude-chatter` | OpenCode plugin built on the npm package. | `opencode` |
| `non7top/claude-chatter-mcp` | MCP server and Antigravity (`agy`) plugin built on this package. | `agy` when run under `agy`, else `claude-chatter` |

The `agent` values apply once the `agent` descriptor field is released.

## When a change reaches the sister repos

After finishing a change here, check whether it touches any of these:

- the descriptor or key file fields the library reads or writes
- the wire protocol (frames, auth, idle notices)
- the public API of `ClaudeClient` or `ClaudeWire`
- the SQLite schema
- CLI commands, flags or output

If it does, tell the user which sister repos are affected and suggest an issue for each, with a one-line summary of what to change. Do not open the issues yourself: they are public posts in other repositories, so wait for the user's go-ahead and show the text first.

## Build, test, lint

Everything runs in a throwaway non-root container through the Makefile. Do not install Python tooling on the host for these.

```
make test      # unittest suite
make lint      # flake8 over claude_chatter/ and tests/
make package   # python -m build
```

## Commits, PRs, CI

- Conventional Commits; the scope names the area (`fix(client):`), never the product. The repo merges with real merge commits, so CI checks every commit in the PR and release-please reads each one that lands.
- Every change goes on its own branch through a PR. Merging needs the user's explicit go-ahead.
