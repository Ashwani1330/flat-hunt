# Private Peenya group pilot

## Send the first card

1. Create a dedicated bot with `/newbot` in the verified BotFather chat. Keep Group Privacy enabled. Save its token as `TELEGRAM_BOT_TOKEN=…` in `data/hermes-company/.env`. Keep the directory private and the file at mode `600`.
2. Create a private Telegram group and add the bot as a regular member. Save the group creator's numeric Telegram user ID in `data/hermes-company/owner-id`. The creator sends `/flatsetup@YOUR_BOT_USERNAME` in the group, substituting the new bot's username.
3. From the checkout, bind the group, initialize the company database schema, and send a reviewed Peenya listing. Replace the example listing ID with one from the company shortlist. Use the default database only if it contains the company dataset.

```fish
.venv/bin/python -m flatscout.company_telegram bind
.venv/bin/python -m flatscout --db data/flatscout.sqlite3 init
.venv/bin/python -m flatscout.company_telegram send 42
```

The bind step verifies that the command came from the private group's creator and that the bot is a regular member with Group Privacy enabled. Run it before starting a gateway for this bot so it is the only consumer of the setup update. The card sender uses the bound group and company campaign, includes reviewed source photos if available, and omits private contact channels and inquiry text. SQLite records one delivery attempt per group and listing. If the outcome is unclear, check the group before attempting recovery. The personal gateway keeps using its own bot.

## Run the interactive pilot

The gateway runs with fresh Hermes state in a standalone container on the pilot laptop. Its only host mounts are the company Hermes profile, the read-only FlatScout plugin, and a directory holding a private Unix socket. That socket exposes Peenya commands through Python. The container has no direct filesystem access to either FlatScout database, personal Hermes state, or the Docker socket. A named profile separates sessions and config. The container provides the filesystem boundary. [Hermes profiles](https://hermes-agent.nousresearch.com/docs/user-guide/profiles) · [Hermes Docker](https://hermes-agent.nousresearch.com/docs/user-guide/docker)

- Set `telegram.require_mention: true`. Keep `observe_unmentioned_group_messages` off and leave Group Privacy enabled. Address the bot by handle, reply to one of its messages, or use a command addressed to it.
- Use `allowed_chats` as the chat boundary, bind `TELEGRAM_GROUP_ALLOWED_CHATS` to the company group, and disable DMs. `TELEGRAM_GROUP_ALLOWED_USERS` admits specified senders from groups, while the chat allowlist admits all members of its listed chats. Adding both does not require both to match. Use the private group's membership for employee access.
- The Hermes plugin uses the chat and sender IDs from the gateway. The Python interface checks the group again and only exposes Peenya. Telegram has zero agent toolsets, and the plugin dispatches supported commands without a model. Outreach approvals and campaign configuration stay on the operator CLI. [Hermes Telegram group controls](https://hermes-agent.nousresearch.com/docs/user-guide/messaging/telegram)

On a fresh setup, run `configure` after `bind` to write the company-only settings. The command preserves any existing `config.yaml` by refusing to overwrite it. From the checkout on Linux:

```fish
.venv/bin/python -m flatscout.company_telegram configure
set fs_root (pwd)
set fs_uid (id -u)
set fs_gid (id -g)
set fs_socket_dir /run/user/$fs_uid/flatscout-company
systemd-run --user --unit=flatscout-company-interface --collect \
  --property=RuntimeDirectory=flatscout-company --property=RuntimeDirectoryMode=0700 \
  --property=Restart=on-failure \
  --working-directory=$fs_root $fs_root/.venv/bin/python -m flatscout.company_interface \
  --socket $fs_socket_dir/api.sock
test -S $fs_socket_dir/api.sock; and docker run -d --init --name flatscout-company-hermes \
  --user $fs_uid:$fs_gid --cap-drop ALL --security-opt no-new-privileges --read-only --tmpfs /tmp \
  --env HERMES_HOME=/opt/data --env HOME=/opt/data/home \
  --mount "type=bind,src=$fs_root/data/hermes-company,dst=/opt/data" \
  --mount "type=bind,src=$fs_root/workflows/hermes/company-plugin,dst=/opt/data/plugins/flatscout-company,readonly" \
  --mount "type=bind,src=$fs_socket_dir,dst=/run/flatscout,readonly" \
  --entrypoint /opt/hermes/.venv/bin/hermes \
  nousresearch/hermes-agent@sha256:bc79a80fc9cb97521f4380c5d5b2ad88e2469e50fc1d5027339bbb42cc206854 gateway run
```

The laptop and both processes need to be running. The current pilot uses the enabled `flatscout-company.service` user unit to start the interface and container together. The commands above are for a fresh manual installation. [Daily operations](../n8n/operations.md)

## Commands and alerts

In the approved Telegram group, send `/flatscout@YOUR_BOT_USERNAME browse` for current matches or `list` for the shared shortlist. Use `show ID`, `shortlist ID`, `submit HTTPS_URL`, or `feedback ID NOTE` after the command. Directly addressing the bot with a property question containing one `#ID` returns its card. Submissions and feedback appear in SQLite under `company_submissions` and `company_feedback`. A submitted link goes into the review queue without being opened or treated as a validated listing.

n8n continues to run discovery. The company service checks SQLite every minute for newly saved eligible Peenya leads, positive recorded owner responses, and recorded visit requests. It includes reviewed photos when available. Otherwise the card directs readers to the source listing. A visit alert asks employees to confirm the time. Group alerts omit the inquiry draft and reply text. Repeated discovery records and repeated positive or visit states do not repost. A delivery with an uncertain result stays claimed for operator review. Reply intake still needs a reviewed owner response recorded through the existing outreach flow.
