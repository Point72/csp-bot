## Command Scheduling

More information coming soon!

## Command Deferral

More information coming soon!

## Running long-running commands in the background

More information coming soon!

## Sending messages over REST

csp-bot runs on csp-gateway, which serves its channels over a REST API. With
`allow_send_messages` turned on, `messages_out` becomes a send channel, so a job
can post a message and have the bot deliver it:

```yaml
# @package _global_
modules:
  bot:
    config:
      allow_send_messages: true
```

```bash
curl -X POST http://localhost:8000/api/v1/send/messages_out \
  -H 'Content-Type: application/json' \
  -H "token: $CSP_BOT_API_KEY" \
  -d '[{"content": "<messageML>deploy finished</messageML>",
        "backend": "symphony",
        "channel": {"id": "..."}}]'
```

The `backend` field names where the message goes; `metadata["backend"]` does the
same and takes precedence, since that is what inbound tagging writes. A message
naming no backend reaches none of them.

Content is whatever the destination expects, so build it with chatom and render
it for the backend rather than writing markup by hand:

```python
from chatom import Format, MessageBuilder

body = MessageBuilder().heading("Deploy finished", level=3).build()
content = body.render(Format.SYMPHONY_MESSAGEML)
```

This is off by default. Turning it on makes the bot relay anything that reaches
its API, so configure authentication at the same time — `MountAPIKeyMiddleware`
rejects unauthenticated requests, but only once it has a key:

```yaml
modules:
  mount_api_key_middleware:
    api_key: ${oc.env:CSP_BOT_API_KEY}
```

## Receiving reactions

The bot publishes each emoji reaction added to or removed from a message on the
`reactions_in` channel, as a chatom `ReactionEvent` with `backend` set. Its own
reactions are left out. Slack, Discord, Telegram, Zulip, and Matrix report
reactions; Symphony and IRC do not. Some platforms need setup first, such as
Slack's `reaction_added` and `reaction_removed` events: see chatom's
"Receive reactions" guide.

Another module reads the channel like any other:

```python
import csp
from chatom.base import ReactionEvent
from csp import ts

from csp_bot.gateway import GatewayChannels, GatewayModule


@csp.node
def log_reaction(event: ts[ReactionEvent]):
    if csp.ticked(event):
        print(event.backend, event.user_id, event.event_type.value, event.emoji, event.message_id)


class ReactionLogger(GatewayModule):
    def connect(self, channels: GatewayChannels) -> None:
        log_reaction(channels.get_channel(GatewayChannels.reactions_in))
```

An event's `message` carries the message ID and channel, not its content. Like
`messages_in`, the channel is not served over REST.

## Restarting after a lost session

A backend session can stop working while its connection stays up. Symphony's
agent, for example, can start rejecting every message with a mention with
`Failed to lookup user` until the bot signs in again. chatom signs in again and
retries the send once. If that does not help, the send fails with
`BackendSessionError`, and the bot exits with status 75 so it starts again with
a new session.

Run the bot under a supervisor that restarts it on a non-zero exit. With
supervisord:

```ini
[program:csp_bot]
autorestart=unexpected
exitcodes=0
```

To keep the bot running instead, so that sends on the lost session keep failing,
turn it off:

```yaml
modules:
  bot:
    config:
      exit_on_lost_session: false
```
