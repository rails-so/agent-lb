# Private Claude pages over HTTP

Agent LB publishes finished HTML as a private Claude page (an artifact) on one designated Claude account. Any program can use it. It needs no Claude Code session, no model and no Claude sign-in on the calling machine.

`AGENT_LB_ANTHROPIC_FRAME_ACCOUNT_ID` names the account that owns the pages. The account may be paused: then it still serves these three calls, and nothing else. Chat, sharing, deleting and the general `/api/frame/*` route stay closed for it.

| Call | Body | Answer |
| --- | --- | --- |
| `POST /v1/artifacts` | `html`, `title`, optional `description`, `icon` | `id`, `url`, `title`, `version`, `private` |
| `PUT /v1/artifacts/{id}` | `html`, `version`, optional `title`, `description`, `icon` | the same; the link stays |
| `GET /v1/artifacts/{id}` | | the same, plus `html` |

`{id}` is the page's id or the last part of its link. `version` is the one you last received. If the page has changed since, the update is refused with 409, so read it first and merge. A page its owner has shared is not updated either, because the change would reach other people.

The route only reads and changes pages it published itself. It marks them with a comment at the end of the page, so the account's other pages stay out of reach, even with their link.

Pages are created private. Only the owner shares or deletes them, on claude.ai. Calls use the same API key and allowed addresses as the other `/v1` routes. The request log lists them as model `artifact`, kind `frame`.
