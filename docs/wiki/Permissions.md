Grants decide everything the bot lets people do: use the bot, run each command, administer it, and post or read through the REST API.
The `permissions:` lists and `/perms` are a shorter way to write the common cases, and the bot turns them into grants.

## Grants

A grant gives, or takes away, a set of actions from a set of subjects in a set of rooms:

```yaml
grants:
  - id: eng-ask
    effect: allow # allow (the default) or deny
    subjects: ["identity:alice", "group:eng", "slack:U01234567"]
    actions: ["command.ask.run"]
    rooms: ["slack:C01*"] # the default is "*"
```

### Subjects

| Subject            | Matches                                                    |
| :----------------- | :--------------------------------------------------------- |
| `svc`              | The csp-gateway principal with that id                     |
| `group:<name>`     | Every principal in that group                              |
| `identity:<name>`  | The csp-bot identity: its chat accounts, and its principal |
| `backend:user_id`  | One chat account, such as `slack:U01234567`                |
| `backend:*`        | Every account on a backend                                 |
| `access:<backend>` | Members of the backend's `user_access_channels`            |
| `*`                | Everyone                                                   |

A chat user matches their account, their backend, their identity if they have one, `access:<backend>` if they are in an access channel, and `*`.
A REST caller matches its principal, its groups, and the identity its principal is linked to.
Someone with no user id matches nothing.

### Actions

| Action                                             | Tier       | Allows                                                                                                |
| :------------------------------------------------- | :--------- | :---------------------------------------------------------------------------------------------------- |
| `bot.use`                                          | read       | Talking to the bot at all                                                                             |
| `command.<name>.run`                               | read       | Running `/<name>`; a command can set a higher tier, and admin-only commands are `admin`               |
| `command.<name>.admin`                             | admin      | Running `/<name>`, its admin features, and changing its permissions                                   |
| `command.<name>.tool.<tool>`                       | the tool's | Letting the agent of `/<name>` use the tool; see [Agent tools](#agent-tools)                          |
| `bot.admin`                                        | admin      | Every `bot.` and `command.` action                                                                    |
| `room.read`                                        | read       | Reading `messages_out` for the room, and its sent messages on the dashboard                           |
| `room.post`, `room.stage`                          | write      | Sending, or staging, messages to the room over REST                                                   |
| `room.edit:own`, `room.delete:own`                 | write      | Changing one's own sent messages from the dashboard                                                   |
| `room.approve`, `room.edit:any`, `room.delete:any` | admin      | Releasing others' staged messages, changing anyone's sent messages                                    |
| `webhook.<name>.send`                              | write      | Posting to the [webhook](Advanced#receiving-webhooks) `<name>` over REST                              |
| `admin`                                            | admin      | Every `room.` and `webhook.` action, approving one's own staged message, and granting rooms it covers |

`room.edit:any` includes `room.edit:own`, and `room.delete:any` includes `room.delete:own`.
Any command admin may also use the bot.

`admin` and `bot.admin` are separate.
An `identity:` subject matches both a person's chat accounts and their REST principal, so if one action covered both, an admin of rooms over REST would become a bot admin in chat, and the other way round.

Earlier configurations wrote `verbs: [post]`; those still load, as `actions: [room.post]`.

### Agent tools

An agent command such as `/ask` offers its model chat tools, such as `send_message`, `read_channel_history`, and `render_image`.
Each tool is an action, `command.<name>.tool.<tool>`, checked when the command runs, in the room where it was typed.
The agent is not offered tools the caller may not use.

| Tools                                                                                                                                                                                            | Tier  |
| :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :---- |
| `read_channel_history`, `search_messages`, `lookup_user`, `lookup_channel`, `get_channel_members`, `get_bot_info`, `get_presence`, `list_recent_attachments`, `download_attachment`, `read_file` | read  |
| `delete_message`                                                                                                                                                                                 | admin |
| every other tool                                                                                                                                                                                 | write |

Whoever may run a command may also use its read and write tools.
The admin tools need an admin of the command, or a grant that names them.
A deny grant takes tools away; this one stops one account from drawing images with `/ask`:

```yaml
grants:
  - effect: deny
    subjects: ["slack:U07654321"]
    actions: [command.ask.tool.render_image, command.ask.tool.generate_image]
```

### Selectors

An entry in `actions` is one of:

- an action, such as `command.ask.run`;
- a glob over actions, such as `command.*.run` or `room.*`;
- a tier, `tier:read`, `tier:write`, or `tier:admin`, for every action of that tier.

### Rooms

Rooms are written as in [room grants](Configuration#rooms): `*`, `backend:*`, or `backend:<room>`, where `<room>` is a channel id, a glob over channel ids, or a room name.
A command is checked against the room it was sent in, so a grant can allow a command in some rooms only.

## How a decision is made

1. If an allow grant for the subject and room gives an admin action over the action asked for (`bot.admin` or `command.<name>.admin` for a command, `admin` for a room), the answer is yes. Admins are never denied.
1. Otherwise, if a deny grant for the subject and room selects the action, the answer is no.
1. Otherwise, the answer is yes if an allow grant for the subject and room selects the action.

A deny grant cannot select `admin`, `bot.admin`, a `.admin` action, or `tier:admin`, since admins are exempt from deny.

### Examples

Everyone may run `/ask` except one account:

```yaml
grants:
  - subjects: ["*"]
    actions: [command.ask.run]
  - effect: deny
    subjects: ["slack:U07654321"]
    actions: [command.ask.run]
```

If `slack:U07654321` is also an admin of `/ask` (`command.ask.admin`), they may still run it.

`/deploy` only in the release rooms, for the release group's identities:

```yaml
grants:
  - subjects: ["identity:alice", "identity:bob"]
    actions: [command.deploy.run]
    rooms: ["slack:C0RELEASE*"]
```

## Permissions as grants

The `permissions:` lists become these grants, rebuilt whenever the configuration or `/perms` changes them:

| Permissions                           | Grant                                                              |
| :------------------------------------ | :----------------------------------------------------------------- |
| bot `admins`                          | allow `bot.admin`                                                  |
| a command's `admins`                  | allow `command.<name>.admin`                                       |
| bot `denied`                          | deny `bot.use` and `command.*.run`                                 |
| a command's `denied`                  | deny `command.<name>.run`                                          |
| bot `allowed` empty                   | allow `*` `bot.use` on each backend without `user_access_channels` |
| a backend with `user_access_channels` | allow `access:<backend>` `bot.use` on that backend                 |
| bot `allowed` not empty               | allow those people `bot.use`                                       |
| a command's `allowed` empty           | allow `*` `command.<name>.run`, unless the command is admin-only   |
| a command's `allowed` not empty       | allow those people `command.<name>.run`                            |

An identity name becomes `identity:<name>`, and accounts stay as they are.
These grants apply in every room.
They are not listed with the other grants and cannot be removed as grants: change them with `/perms`, or in the configuration.

This configuration:

```yaml
permissions:
  admins: [alice]
  denied: ["slack:U07654321"]
  commands:
    schedule:
      allowed: [alice, "slack:U02222222"]
```

decides the same as these grants:

```yaml
grants:
  - subjects: ["identity:alice"]
    actions: [bot.admin]
  - effect: deny
    subjects: ["slack:U07654321"]
    actions: [bot.use, command.*.run]
  - subjects: ["*"]
    actions: [bot.use]
  - subjects: ["identity:alice", "slack:U02222222"]
    actions: [command.schedule.run]
  - subjects: ["*"]
    actions: [command.help.run, command.echo.run] # and every other command that is not admin-only
```

Grants added at runtime, from the dashboard or the REST API, may only give `room.` actions and `admin`.
Grants that decide who may use the bot and its commands come from the configuration or `/perms`, so an admin of some rooms cannot make anyone a bot admin.

Use `permissions:` for who may use the bot and its commands, and grants for anything the lists cannot say, such as a command in some rooms only.
