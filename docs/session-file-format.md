# Session file format

Every live Claude Code session writes a small JSON file under `~/.claude/sessions`. `claude-chatter` finds peers by reading these files and registers its own bridges by writing the same kind of file.

Anthropic does not document this file. The [cross-session messaging page](https://code.claude.com/docs/en/cross-session-messaging) covers the inbox socket, the `CLAUDE_CODE_MESSAGING_SOCKET` and `CLAUDE_CODE_MESSAGING_TOKEN` environment variables and `/list-agents`, but not the fields of the descriptor. Everything below comes from three sources, and each statement says which:

- **Observed**: read from real files or from a running Claude Code on one Linux machine (WSL 2), Claude Code 2.1.352, five live interactive sessions.
- **Library**: read from this repository's code.
- **Guessed**: a reading of the field name or of one observation, not verified. These may be wrong, and Claude Code can change any of it.

## Files

All files live in `~/.claude/sessions`.

| File | Written by | Content |
| :- | :- | :- |
| `<pid>.json` | Claude Code for its sessions; this library for its bridges | The session descriptor |
| `<pid>.<sha256>.key` | the same | The peer token, mode 0600 |
| `bridge-<name>-<pid>.json` | this library only | A copy of the bridge's descriptor, keyed by name and pid so same-named sessions do not share a file |

Observed: the `<sha256>` in a key file name is the SHA-256 hex digest of the descriptor's `messagingSocketPath` string (checked on one session, the digest matched the file name). Library: `register_descriptor` builds the name the same way.

Observed: the key file holds exactly three keys, `peerToken`, `procStart` and `pidDomain`. Library: `scan_sessions` accepts a key file that is JSON with `peerToken`, or a file holding the raw token.

## Descriptor fields

Observed in the descriptors of live interactive Claude Code sessions. Four of the five had exactly these 19 keys; the fifth also had the two optional keys at the end.

| Field | Type | Observed value or example | Notes |
| :- | :- | :- | :- |
| `pid` | integer | process id | Observed: it is the file name. |
| `sessionId` | string | UUID | Observed: it can change while the pid stays the same (see `formerNames`). |
| `cwd` | string | working directory | |
| `startedAt` | integer | epoch milliseconds | Units from the magnitude of the values. |
| `procStart` | string | `"10084530"` | Observed: equals field 22 of `/proc/<pid>/stat` (checked on one session). Guards against pid reuse. |
| `version` | string | `"2.1.352"` | Claude Code version. |
| `peerProtocol` | integer | `1` | Only 1 observed. |
| `peerFeatures` | list of strings | `notify_idle`, `reply_across_default_dirs`, `artifact_yield`, `stops_memory_move` | The same four in all five. |
| `kind` | string | `"interactive"` | Only `interactive` seen in Claude Code's own files. |
| `entrypoint` | string | `"cli"` | Only `cli` seen. |
| `pidDomain` | string | `linux:<machine-id>:pid:[<pid namespace inode>]` | Observed form. Library: compared with the local value to skip sessions from another PID namespace or machine. |
| `asksForConvertedSkills` | null | `null` | Null in all five. |
| `messagingSocketPath` | string | `/run/user/<uid>/cc-socks/<pid>.sock` | The session's inbox socket. The official page also names `/tmp/cc-socks-<uid>` as a fallback directory. |
| `name` | string | session name | |
| `nameSource` | string | `"auto"` | Only `auto` seen. |
| `nameSince` | integer | epoch milliseconds | |
| `status` | string | `"idle"`, `"busy"` | Both seen. |
| `updatedAt` | integer | epoch milliseconds | Equal to `statusUpdatedAt` in five files. In a later read of one session it was 1.4 s later than `statusUpdatedAt` and equal to `nameSince`. |
| `statusUpdatedAt` | integer | epoch milliseconds | Equal to `updatedAt` in five files, earlier than it in that one later read. |
| `sessionSince` | integer | epoch milliseconds | Optional. Seen in one file. |
| `formerNames` | list of objects | `{"name", "until", "sessionId"}` | Optional. Seen in one file. |

In the file that had the optional keys, `formerNames[0].until` equals `nameSince`, and the `sessionId` inside `formerNames` differs from the top-level `sessionId`. So the session got a new id and a new name at the same moment.

Observed: Claude Code's `ListAgents` shows the `kind` of each listed session (`interactive` or `bg`), and lists sessions whose descriptors this library wrote.

## What this library reads

Library: `ClaudeWire.scan_sessions` and `ClaudeClient.verify_and_purge_sessions` read every `*.json` in the directory and:

- skip a file whose `pidDomain` differs from the local one;
- keep a session only when `pid` is alive and, on Linux, `procStart` matches field 22 of `/proc/<pid>/stat`;
- take `name` (default `session-<pid>`), `sessionId`, `messagingSocketPath` (as `socket`), `cwd`, `kind` (default `interactive`), `updatedAt`, `status` (default `active`), `jobId` and `parkedJobId`;
- take `version`, `clientVersion`, `entrypoint`, `peerProtocol` and `peerFeatures` as they are (`null` when absent), and resolve `agent` (see below);
- take the token from the first `<pid>.*.key` file.

Every other field is dropped, so the rename history does not reach the peer dict.

`agent` is the descriptor's `agent` when it is a non-empty string. Otherwise it is `claude` when the descriptor has both `version` and `peerProtocol` (Claude Code's shape), otherwise `unknown`. `chatter list` shows it as the AGENT column and `chatter list --agent <value>` filters on it.

`ClaudeClient.resolve_session_name` also reads `bridge-*.json` and uses `pid`, `procStart`, `kind`, `projectPath` or `cwd`, `cwdDigest` and `name`.

## What this library writes

Library: `ClaudeWire.register_descriptor` writes `<pid>.json`, an identical `bridge-<name>-<pid>.json` and the key file. It writes them once at registration and again on a rename. It never updates `status` or `updatedAt` afterwards.

It differs from the Claude Code files above in these ways:

| Field | Library value | Claude Code (observed) |
| :- | :- | :- |
| `version` | hard-coded `"2.1.353"`, the latest Claude Code release when it was last bumped. It mostly indicates the latest Claude Code version the library was tested against. | the real Claude Code version |
| `agent` | the `agent` passed to `register_session_descriptor`, else `$CHATTER_AGENT`, else `"claude-chatter"` | not present |
| `clientVersion` | `<tool version>/<library version>`, for example `1.4.2/0.5.0`. The tool version comes from `agent_version` (or `$CHATTER_AGENT_VERSION`), `na` when none is given. The library version is the installed `claude-chatter` package, `unknown` when not installed. Split on the last `/`. | not present |
| `peerFeatures` | `notify_idle`, `reply_across_default_dirs`, `artifact_yield` | those three plus `stops_memory_move` |
| `nameSource` | `"user"` | `"auto"` |
| `kind` | `"bg"` for the standalone daemon and bridges | `"interactive"` |
| `projectPath`, `cwdDigest` | written | not present |
| `asksForConvertedSkills` | not written | present, null |

Observed: Claude Code still lists these sessions in `ListAgents`, with the extra keys, the other `version` and the missing `asksForConvertedSkills`. Whether it needs any of the missing keys for something other than listing is not known.

## Guessed

Not verified. Treat as hypotheses.

| Field | Guess | Basis |
| :- | :- | :- |
| `kind` | `interactive` is a terminal session, `bg` a background or headless one. Other values may exist. | `ListAgents` labels, and the official page's mention of background sessions. No real background-session descriptor was seen. |
| `entrypoint` | How the session was launched. | Only `cli` seen. |
| `peerProtocol` | Version of the messaging protocol. | Only `1` seen. |
| `peerFeatures` | Capabilities the session advertises to peers. `notify_idle` matches the idle-notice feature on the official page. The meaning of the other three is unknown. | Names only. |
| `asksForConvertedSkills` | Unknown. | Null in every file. |
| `nameSource` | `auto` means Claude Code chose the name. `user` would mean the user set it (`/rename` or `--name`). | One value seen. |
| `nameSince` | When the current name was set. | Equals `until` in `formerNames` in the one file that has it. |
| `sessionSince`, `formerNames` | Written after a session changes id and name inside one process. What triggers that is unknown (`/clear`, `/rename` and resume are candidates). | One file. |
| `status`, `updatedAt`, `statusUpdatedAt` | Both timestamps record the last status change, not a heartbeat. `idle` and `busy` are not the only values, and the library's default `active` has not been seen. | The two timestamps were equal in five files; in a later read of one session they differed, with `updatedAt` equal to `nameSince`, so `updatedAt` may also move on a rename. One session's pair did not change over two reads minutes apart while its status stayed `busy`. A status change was not watched. |
| `jobId`, `parkedJobId` | Present on sessions that belong to a background job. | The library reads them for `chatter jobs`. Never seen in a file here. |
| Required fields | Claude Code needs only some of the fields to list a peer. | Library descriptors lack one key and still list. In the live test above, `version` and `peerProtocol` were not needed for listing or delivery. Which other fields are needed is unknown. |

## Custom fields

The library also writes `agent` and `clientVersion`, which Claude Code does not write. Observed: Claude Code 2.1.352 still lists a bridge whose descriptor has them.

Observed, in one live test (one Claude Code 2.1.352 session, `ListAgents` and `SendMessage` only): a bridge was still listed after its descriptor's `version` was set to the library version, after `version` was removed, after `version` and `peerProtocol` were both removed, and with `peerProtocol` set to `2`. A message sent to the bridge with `version` and `peerProtocol` both removed reached its inbox. Not tested: delivery with `peerProtocol` set to `2`, other Claude Code versions, and Claude Code paths other than those two tools.

Observed: this library already adds two keys that Claude Code does not write, `projectPath` and `cwdDigest`, and Claude Code's `ListAgents` still lists those sessions. So an unknown key does not stop a session from being listed.

Guidance for adding more:

- Only add keys to descriptors this library writes. Do not edit a file Claude Code owns: it presumably rewrites its own file when `status` changes (not watched), and whether it keeps unknown keys is not known.
- Put new keys under one namespaced key, for example `"chatter": {...}`, so they cannot collide with a key that Claude Code adds later.
- Readers must ignore keys they do not know and must not require a custom key to be present.
- Not known: whether a future Claude Code rejects or strips unknown keys in a file it did not write.
