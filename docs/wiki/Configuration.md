Configuration for `csp-bot` is driven by [`ccflow`](https://github.com/Point72/ccflow).
`ccflow` leverages [Pydantic](https://docs.pydantic.dev/latest/) for type validation, and combines it with [Hydra](https://hydra.cc/) / [OmegaConf](https://omegaconf.readthedocs.io/en/2.3_branch/) for config-driven initialization.
The [`ccflow` examples](https://github.com/Point72/ccflow/wiki/First-Steps) provide a nice overview of its functionality.

In `csp-bot`, this means commands, backends, and their settings are all controlled from a small set of composable yaml files.

## Two config groups

`csp-bot` exposes two Hydra config groups:

- `gateway` — assembles the bot module and the `csp-gateway` server around it.
- `backend` — one fragment per chat platform (`slack`, `discord`, `symphony`, `telegram`, `zulip`, `irc`, `matrix`), each contributing its configuration to the bot.

The `backend` group is what makes running against any mix of platforms easy.
Because each fragment writes to a different field of the bot config, you can select **any combination** of them at once.

## Selecting backends

The bare `bot` gateway has no backends of its own.
Add backends by listing them from the `backend` group:

```bash
# One backend
csp-bot-start +gateway=bot +backend='[slack]'

# Any combination — no dedicated config required
csp-bot-start +gateway=bot +backend='[slack,telegram]'
csp-bot-start +gateway=bot +backend='[slack,discord,symphony,telegram]'
```

Each backend reads its credentials from environment variables, so nothing else is required on the command line.
See [Backends](Backends) for the full list of variables.

## Pre-canned gateways

For the common cases, ready-made `gateway` configs select the backends for you:

| Gateway             | Backends                              |
| :------------------ | :------------------------------------ |
| `+gateway=slack`    | Slack                                 |
| `+gateway=discord`  | Discord                               |
| `+gateway=symphony` | Symphony                              |
| `+gateway=telegram` | Telegram                              |
| `+gateway=mixed`    | Slack + Discord                       |
| `+gateway=all`      | Slack + Discord + Symphony + Telegram |
| `+gateway=bot`      | none — add your own with `+backend`   |

```bash
csp-bot-start +gateway=all
```

## Using a local config file

Selecting backends from the command line is convenient, but a small yaml file is easier to version and share.
Hydra unions configs, so a local file only needs to declare which gateway it builds on:

**example/bot/slack.yaml**

```yaml
# @package _global_
defaults:
  - /gateway: slack
  - _self_

bot_name: CSP Bot

# Tokens are read from the environment: SLACK_BOT_TOKEN, SLACK_APP_TOKEN
# csp-bot-start --config-dir=example +bot=slack
```

To pick your own mix of backends in a file, build on the bare `bot` gateway and list them:

**example/bot/custom.yaml**

```yaml
# @package _global_
defaults:
  - /gateway: bot
  - /backend:
      - slack
      - telegram
  - _self_

bot_name: CSP Bot
```

Run either with:

```bash
csp-bot-start --config-dir=example +bot=slack
csp-bot-start --config-dir=example +bot=custom
```

## What a gateway config expands to

A `gateway` config is built from the bare `bot` skeleton plus the selected `backend` fragments.
The `bot` gateway defines the bot module and an empty `BotConfig`:

```yaml
# @package _global_
defaults:
  - /modules
  - _self_

bot_name: CSP Bot

modules:
  bot:
    _target_: csp_bot.Bot
    config:
      _target_: csp_bot.BotConfig
```

Each `backend` fragment fills in one field of that `BotConfig`.
For example, the `slack` fragment:

```yaml
# @package modules.bot.config
slack:
  _target_: csp_bot.SlackConfig
  bot_name: ${bot_name}
  config:
    _target_: chatom.slack.SlackConfig
    bot_token: ${oc.env:SLACK_BOT_TOKEN}
    app_token: ${oc.env:SLACK_APP_TOKEN}
```

Selecting `+backend='[slack,telegram]'` merges the `slack` and `telegram` fragments into the same `BotConfig`, leaving the unused backends unset.
The per-platform `config` block is the corresponding [`chatom`](https://github.com/Point72/chatom) backend config, so any field that backend supports can be set here.

All of these configs live in-source under [csp_bot/config](https://github.com/Point72/csp-bot/tree/main/csp_bot/config); copy or extend them as the basis for your own.

## Room grants

With `allow_send_messages`, anyone who can reach the REST API can make the bot post anywhere it is a member.
Room grants limit that per caller and per room.
They need csp-gateway's `MountPrincipalMiddleware` with `csp_bot.BotAuthorizer` as its authorizer, which takes the place of `MountAPIKeyMiddleware`:

**example/bot/grants.yaml**

```yaml
# @package _global_
modules:
  bot:
    config:
      allow_send_messages: true
      grants:
        - subjects: [tim]
          actions: [admin]
          rooms: ["*"]
        - subjects: [svc]
          actions: [room.post]
          rooms: ["symphony:Deploys"]
  mount_principal_middleware:
    _target_: csp_gateway.MountPrincipalMiddleware
    store:
      path: principals.json
      principals:
        - id: tim
        - id: svc
          kind: service
      api_keys:
        - principal_id: tim
          token: ${oc.env:CSP_BOT_TIM_KEY}
        - principal_id: svc
          token: ${oc.env:CSP_BOT_SVC_KEY}
    authorizer:
      _target_: csp_bot.BotAuthorizer
  mount_bot_dashboard:
    _target_: csp_bot.BotDashboard

gateway:
  modules:
    - /modules/bot
    - /modules/mount_rest
    - /modules/mount_controls
    - /modules/mount_channels_graph
    - /modules/mount_outputs
    - /modules/mount_principal_middleware
    - /modules/mount_bot_dashboard
```

```bash
csp-bot-start --config-dir=example +gateway=symphony +bot=grants
```

When grants are configured but no `BotAuthorizer` is mounted, the bot logs a warning and the gateway does not check them.

### Subjects

A grant's `subjects` name who it applies to:

| Subject           | Matches                                                   |
| :---------------- | :-------------------------------------------------------- |
| `svc`             | The csp-gateway principal with that id                    |
| `group:<name>`    | Every principal in that group                             |
| `identity:<name>` | The principal linked to that csp-bot identity (see below) |

Grants also decide who may use the bot and run its commands, with chat subjects such as `slack:U01234567`, deny grants, and `bot.` and `command.` actions; see [Permissions](Permissions).

### Rooms

A room pattern is one of:

- `*`, every room on every backend;
- `<backend>:*`, every room on one backend, such as `slack:*`;
- `<backend>:<room>`, where `<room>` is a channel id or a glob matched against channel ids, such as `slack:C0123ABCD` or `slack:C01*`, or a room name without glob characters, such as `symphony:Deploys`.

The backend part cannot be a glob.
The bot looks up the channel id of each room name once it starts, and uses it only when the backend finds a room with exactly that name; otherwise it logs a warning.
Grants are checked against the channel id a message is sent to, never against the channel name the message carries.

### Actions

| Action            | Allows                                                                             |
| :---------------- | :--------------------------------------------------------------------------------- |
| `room.post`       | `POST /api/v1/send/messages_out` for the room                                      |
| `room.stage`      | `POST /api/v1/stage/messages_out` for the room                                     |
| `room.approve`    | Releasing or rejecting someone else's staged message for the room                  |
| `room.read`       | Reading `messages_out` for the room, and its sent messages on the dashboard        |
| `room.edit:own`   | Editing one's own sent messages for the room from the dashboard                    |
| `room.edit:any`   | Editing anyone's sent messages for the room from the dashboard                     |
| `room.delete:own` | Deleting one's own sent messages for the room from the dashboard                   |
| `room.delete:any` | Deleting anyone's sent messages for the room from the dashboard                    |
| `admin`           | Everything above, approving one's own staged message, and granting rooms it covers |

Earlier configurations wrote these as `verbs`, without the `room.` prefix, such as `verbs: [post]`; those still load.

Chat `/messages edit` and `/messages delete` do not check these verbs.

Requests for any channel other than `messages_out` need the verb on `*`.
A caller with `stage` but not `post` on a room gets a 403 from `/send` that points it to `/stage/messages_out`.

Grants from configuration are fixed.
Grants added at runtime are kept in the bot's state store, and only someone with `admin` on every room in a grant can add or remove it.
They may only give `room.` actions and `admin`.

### Message owners

The authorizer stamps each message it allows with `metadata["owner"]`, the principal's id, and `metadata["source"]`, `api` or `staged`, replacing anything the caller set.
Replies to chat commands get `source` set to `command`.
To give them an owner, link the principal to the author's identity with `principal_links`, which maps principal ids to identity names:

```yaml
modules:
  bot:
    config:
      identities:
        tim:
          refs: ["slack:U0123ABCD", "symphony:12345"]
      principal_links:
        tim: tim
```

Each linked identity must exist in `identities`.
The sent-message catalog (`/messages`) keeps `owner` and `source` for each message.

### Audit log

The bot appends an entry to its audit log for each send the authorizer allows, each call to a webhook, each refused send, stage, or approval, each stage, remove, release, and reject of a staged message, each grant change, each edit or delete of a sent message, and each principal or key change made from the dashboard.
An entry has the time, the principal, the action, the room, whether it was allowed, and the message or staging id.
Entries are kept in the state store under the `csp_bot.audit` namespace for 365 days.

## Dashboard

`csp_bot.BotDashboard` adds five tabs to the gateway's web UI, Messages, Approvals, Backends, Access, and Audit, and the `/api/v1/bot/...` routes they call.
It needs the room grants setup above; without a `MountPrincipalMiddleware` whose authorizer is a `BotAuthorizer`, it logs a warning and mounts nothing.
Install the `dashboard` extra and start the gateway with its UI:

```bash
pip install "csp-bot[dashboard]"
csp-bot-start --config-dir=example +gateway=symphony +bot=grants start.ui=true
```

The dashboard opens on Messages, with Approvals, Backends, Access, and Audit beside it.
A browser without a session goes to the sign-in page and returns to the dashboard afterwards.
Without `store.path`, principals and keys created from the Access page are lost when the gateway restarts.

Each page shows a viewer only what their grants cover:

| Page      | Shows                                                                                                                    | Actions                                                                                                                  |
| :-------- | :----------------------------------------------------------------------------------------------------------------------- | :----------------------------------------------------------------------------------------------------------------------- |
| Messages  | Sent messages in rooms where the viewer has `read`                                                                       | Filter by text, room, owner, and source; edit and delete, with `edit:own` or `edit:any` and `delete:own` or `delete:any` |
| Approvals | Staged messages in rooms where the viewer has `approve`, and their own staged messages where they have `admin`           | Approve and reject                                                                                                       |
| Backends  | Each configured backend, the bot's name and id there, and the rooms the bot is in, for any `admin`                       | Look up a room; looking up a user needs `admin` on `*`                                                                   |
| Access    | Every principal for `admin` on `*`, otherwise the service principals the viewer created; grants in rooms they administer | Create service principals, keys, and grants; links and chat identities need `admin` on `*`                               |
| Audit     | Entries the viewer made or whose rooms they administer                                                                   | Filter by room, principal, and action                                                                                    |

Creating a service principal needs `admin` on at least one room.
A key for a principal can be created, rotated, or revoked by an `admin` on `*`, or by whoever created the principal while they administer every grant that names it.
A new key's secret is shown once.

The Access page shows access by person or service, by room, and, for an `admin` on `*`, by chat identity.
New grant opens a form that picks who from known principals, groups, and identities, and a room from the rooms the bot is in on a backend, or by name, which is checked against the backend.
A principal's or a room's own New grant starts the form on that principal or room.
The grant names the room by id, so renaming the room does not change what the grant covers.
Its Chat identities view adds an account to an identity, or creates the identity, from a user lookup, and removes accounts that did not come from configuration.

The Messages and Audit tables show the newest 100 matching rows, and Load more fetches the next 100.
Filters are applied on the server, so they search every stored row, not only the loaded ones.
Opening a message loads its full text.
For a message sent before the bot recorded message text, the editor shows the copy the backend returns, which can use different markup than the bot sent.

An open page updates when grants change.
When a viewer's key is revoked or their groups change, an open page keeps its view until it is reloaded, but each action it sends is checked again and refused if no longer allowed.

## Configure an agent model

Install the agent dependencies:

```bash
pip install "csp-bot[agent]"
```

Define an agent command and its Hydra model:

```python
from typing import Type

from pydantic_ai import Agent

from csp_bot.commands import AgentCommand, AgentCommandModel


class AskCommand(AgentCommand):
  def command(self) -> str:
    return "ask"

  def name(self) -> str:
    return "Ask"

  def help(self) -> str:
    return "Ask the configured model a question"

  def build_agent(self, command):
    toolset = self.build_toolset(command)
    return Agent(
      self.get_model(),
      toolsets=[toolset] if toolset else [],
      instructions="Answer questions using the available chat tools.",
    )

  def build_prompt(self, command) -> str:
    return " ".join(command.args)


class AskCommandModel(AgentCommandModel):
  command: Type[AgentCommand] = AskCommand
```

Set `model_name` when registering the command:

```yaml
gateway:
  commands:
  - _target_: my_bot.AskCommandModel
    model_name: "github-copilot:<model>"
```

`model_name` accepts PydanticAI's fully qualified model strings:

| Credential source                   | Model string                    |
| ----------------------------------- | ------------------------------- |
| Anthropic API or configured gateway | `anthropic:<model>`             |
| Codex login                         | `openai-codex:<model>`          |
| GitHub Copilot token                | `github-copilot:<model>`        |
| OpenRouter API key                  | `openrouter:<provider>/<model>` |

Use `codex login` before selecting `openai-codex:`. The bot reads the login
from `~/.codex/auth.json` (or `$CODEX_HOME/auth.json`) and writes refreshed
tokens back to it, because each refresh token works only once. For the other providers,
set the environment variables documented by PydanticAI for that provider.
Provider credentials are resolved by PydanticAI and are not stored by
`csp-bot`.

### Use the Claude Agent SDK runtime

Install the separate Claude Agent SDK extra:

```bash
pip install "csp-bot[claude-agent]"
```

Inherit from `ClaudeAgentCommand` when the command should run through the
Claude Agent SDK rather than a PydanticAI model provider:

```python
from typing import Type

from csp_bot.commands import AgentCommand, AgentCommandModel, ClaudeAgentCommand


class ClaudeAskCommand(ClaudeAgentCommand):
  def command(self) -> str:
    return "claude"

  def name(self) -> str:
    return "Claude"

  def help(self) -> str:
    return "Ask Claude a question"

  def build_prompt(self, command) -> str:
    return " ".join(command.args)


class ClaudeAskCommandModel(AgentCommandModel):
  command: Type[AgentCommand] = ClaudeAskCommand
```

Register it with a Claude model name:

```yaml
gateway:
  commands:
  - _target_: my_bot.ClaudeAskCommandModel
    model_name: "claude-sonnet-4-6"
```

The Claude runtime exposes the invocation backend's Chatom MCP tools and the
command's `mcp_servers`. It does not enable Claude Code's file, shell, or
ambient project tools. Claude Agent SDK authentication is resolved by the SDK
in the bot process environment.

### Attach images

An agent command can attach PNGs in two ways, set with `image`:

- `model`: an image model behind an OpenAI-compatible images endpoint, used
  by the `generate_image` tool for pictures.
- `renderers`: local programs that draw a PNG from source the model writes,
  used by the `render_image` tool for diagrams, flowcharts, and charts.

```yaml
gateway:
  commands:
  - _target_: my_bot.AskCommandModel
    model_name: "github-copilot:<model>"
    image:
      model:
        name: gpt-image-1
        base_url_env: OPENAI_BASE_URL
        api_key_env: OPENAI_API_KEY
      renderers:
      - kind: graphviz
      - kind: imagemagick
      - kind: svg
        timeout: 5
```

| Renderer      | The model writes                 | Program                        |
| ------------- | -------------------------------- | ------------------------------ |
| `graphviz`    | Graphviz DOT                     | `dot`                          |
| `imagemagick` | ImageMagick MVG drawing commands | `magick`, or `convert` for IM6 |
| `svg`         | An SVG document                  | `rsvg-convert` (librsvg)       |

The bot looks for each program on `PATH`, or at `executable` if it is set,
and leaves out renderers whose program is missing. Each renderer also takes
`timeout` (seconds, default 10), `max_source_chars`, `max_pixels`, and
`max_output_bytes`.

A render runs without a shell in an empty temporary directory, with a minimal
environment. The bot refuses source that would read other files: Graphviz
images, shape files, and font paths; MVG `image` primitives, `@file` text, and
`url()` fills; and SVG entities and references outside the document.
ImageMagick also runs under a policy that allows only the MVG and PNG coders.
Graphviz has no sandbox of its own, so its source is first rewritten with
`dot -Tcanon` and checked in that form.

Without `image`, the agent has neither tool. [Grants](Permissions#agent-tools) decide who may use them. Under the Claude Agent SDK
runtime, the same tools are part of its Chatom MCP server.
