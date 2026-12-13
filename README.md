# Matrix Workroom

Type `!workroom Lab notes` in your private, encrypted Matrix conversation with Hermes. If your Matrix client sends slash commands to the bot, `/workroom Lab notes` works too. The same Hermes account creates a new room, invites you, and replies with its link. Enter that room and send your first message to begin a separate conversation on the same agent; no transcript is copied. Room creation itself makes no model call and does not interrupt, reset or steer another turn.

## Before enabling

- Use a Hermes build with plugin `busy_policy="dispatch"` support (commit `f476899bbdf9b535d519faca9080b50e197888ae` or equivalent; tested on `15bfe85f8fb14c5b2cd02d24fc25193c359fdb36`). Do not define a `quick_commands.workroom` on that profile, which would intercept the name.
- Use one Matrix bot identity bound to this profile. Its existing profile-scoped `MATRIX_HOMESERVER` must be a HTTPS origin, its `MATRIX_USER_ID` must name the bot, `MATRIX_ACCESS_TOKEN` must authenticate that account, and `MATRIX_E2EE_MODE` must be `required`. Use the profile's existing values; don't copy them to this plugin. Owner and bot must be on the same homeserver. Do not enable v1 on two profiles sharing a Matrix account: their command receipts and new-room routing would not necessarily share the same owner.
- On the intended profile, install from the Git repository and leave it disabled until you bind the owner. Replace `REVIEWED_COMMIT` with the full commit SHA from the release you reviewed:

  ```sh
  hermes plugins install https://github.com/steveonjava/hermes-matrix-workroom --ref REVIEWED_COMMIT --no-enable --yes-deps
  ```

  A manual install can instead copy the contents of a reviewed checkout into the profile's `plugins/matrix-workroom` directory. Validate the installed directory with `hermes plugins validate PATH_TO_MATRIX_WORKROOM`. Configure the plugin settings (merge them into the existing profile config; do not replace other entries):

  ```yaml
  plugins:
    entries:
      matrix-workroom:
        settings:
          owner_mxid: '@operator:example.test'
          allow_unencrypted_origin: false
  ```

  Then use `hermes plugins enable matrix-workroom` on the intended profile and the runtime's supported reload/drained-start path as needed. The plugin also requires the exact configured owner, a recent native command event, and an invite-only source room containing only that owner and this bot. It never invites a different recipient based on command arguments or a display name.
- Run one supervised real command while a harmless turn is already in progress. Confirm the original turn completes, the link opens only the owner/bot room, the invite and encrypted membership are right, and a first message plus follow-up work in a different session. Repeat on a second profile only after its native configuration is verified. Plugin validation alone does not establish Matrix routing, device trust or live E2EE delivery. Roll back by disabling the plugin via the same profile-scoped path; leave created rooms and request receipts intact.

## Safety and recovery

The create request is private, unlisted, invite-only and non-federating, with encryption from creation, guests forbidden and history limited to joined members. Titles are one line of up to 64 printable characters. A room title is Matrix state metadata visible to your homeserver, not encrypted message content: don't put secrets in the title.

By default the command requires an encrypted origin. Set `allow_unencrypted_origin: true` (a YAML boolean, not a quoted string) to also allow it from an existing private, invite-only plaintext room shared by exactly the configured owner and bot. The plaintext event must be an unedited text command matching the requested title. It is rejected in rooms marked encrypted. The homeserver can read the command and link in a plaintext room; the new workroom is still encrypted, and the bot must still run in E2EE `required` mode. Enabling E2EE support on the bot does not encrypt old DMs. The plugin connects directly over verified HTTPS using HTTPX's default trust store; environment proxies and CA overrides are not used.

The bot makes at most one `createRoom` POST per native command event within this profile. A durable receipt records the claim before the POST. Verified results include the current owner membership (`invited` or `joined`). A lost response does not trigger another POST. A re-delivery of the same event can look up the room by its request stamp; an absent or incomplete readback is not proof no room was created. Check your invites and reconcile before sending another command. A genuinely new command event can create a new room even if you reuse the same title. Do not delete the ledger to recover a lost reply.

Based on the room-creation pattern from [Iamlel/hermes-matrix-utils](https://github.com/Iamlel/hermes-matrix-utils/tree/041285a9d80a8d582492bc6ea08bf07ec4bddf64), MIT. Only the workroom command is registered; no hooks, skill trigger, worker profile or extra launcher.
