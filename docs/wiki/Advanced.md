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

## Receiving webhooks

The bot can be the target of another system's webhook, such as an alert manager or a build server.
Each webhook has a name in the bot's config, and accepts any JSON at `POST /api/v1/bot/webhooks/<name>`:

```yaml
# @package _global_
modules:
  bot:
    config:
      webhooks:
        alerts:
          rules:
            - when:
                status: firing
                alerts.0.labels.severity: "crit*"
              room: "symphony:Operations"
              template: "{alerts.0.labels.alertname}: {alerts.0.annotations.summary}"
        builds: {}
      grants:
        - subjects: [alertmanager]
          actions: [webhook.alerts.send]
```

```bash
curl -X POST http://localhost:8000/api/v1/bot/webhooks/alerts \
  -H 'Content-Type: application/json' \
  -H "token: $ALERTMANAGER_API_KEY" \
  -d '{"status": "firing", "alerts": [{"labels": {"alertname": "DiskFull", "severity": "critical"}}]}'
```

The caller must be a principal with a grant for `webhook.<name>.send`, so the bot needs csp-gateway's `MountPrincipalMiddleware`, set up as for [room grants](Configuration#room-grants).
`admin` and `tier:write` also allow it.
The bot answers 202 once it has taken the payload, 403 for a caller without the grant, and 404 for a webhook that is not configured.
Each call is written to the audit log.

A webhook's `rules` post messages without any code.
Each rule whose `when` matches posts its `template` to its `room`.
`when` maps dotted paths into the payload to a glob that the value must match, and a number in a path indexes a list.
A rule without `when` matches every payload.
`room` is `backend:` and then the channel's id or its name. The bot looks names up when it starts, and takes a room it cannot find by that exact name as a channel id.
In the template, `{dotted.path}` is replaced by that value, or by nothing when the payload has none, and the text is escaped for the room's chat platform.

A rule with `stage: true` holds its message as a staged message until someone with `approve` on its room releases it, as for a message [staged over REST](Configuration#room-grants). It needs `allow_send_messages`.

Some senders cannot send an API key but sign the body with a shared secret, as GitHub does.
Give such a webhook a `secret`, and have the sender post to `/bot/webhooks/<name>`, outside `/api/v1`:

```yaml
webhooks:
  pushes:
    secret: ${oc.env:PUSHES_WEBHOOK_SECRET}
    signature_header: X-Hub-Signature-256  # the default
```

The signature is the hex HMAC-SHA256 of the body with the secret, with or without `sha256=` in front.
A request whose signature matches needs no grant and is recorded as the principal `webhook:<name>`. Any other is answered 401.
A webhook without a secret takes no signed requests.

For anything more than that, give the payload to a [listener](Writing-Commands#listen-to-every-message-in-a-room).
A listener receives the webhooks listed in its `webhooks`, which may be globs, in `on_webhook`:

```python
class Builds(Listener):
    name: str = "builds"
    background: bool = True

    def on_webhook(self, ctx: CommandContext) -> Message | None:
        build = ctx.webhook.payload
        if build["result"] == "failed":
            return Message(content=f"Build {build['id']} failed", channel_id="<channel id>", backend="slack")
```

```yaml
gateway:
  commands:
    - _target_: builds.BuildsModel
      webhooks: [builds]
```

`ctx.webhook` has the webhook's `name`, the `payload`, and the `principal` that posted it.
A webhook comes from no chat room, so a message the listener returns must say its `backend` and channel.
The payloads also tick on the gateway's `webhooks_in` channel, for other modules.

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
