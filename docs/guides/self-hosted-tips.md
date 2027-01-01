# Self-Hosted Stoat Tips

This guide is for community admins who are migrating to a Stoat instance they operate themselves. Self-hosting gives you full control over limits and configuration, which makes large migrations significantly easier.

!!! info "Official hosted service"
    If you are using `api.stoat.chat` rather than your own server, skip this guide. The limits and configuration covered here only apply to self-hosted instances.

---

## Configuration Files

Self-hosted Stoat uses two configuration files:

- **`Revolt.toml`**: the main configuration file. Edit with care; most settings have sensible defaults.
- **`Revolt.overrides.toml`**: place your customizations here. Values in this file take precedence over `Revolt.toml`. Use this file so your changes survive updates.

!!! tip "Use overrides, not the main config"
    Always make your changes in `Revolt.overrides.toml`. If you edit `Revolt.toml` directly, your changes may be overwritten when you update Stoat.

---

## Raising Limits for Migration

The default limits in Stoat are designed for general community use. For large imports, you may
need to raise the channel, emoji, or upload-body limits.

| Setting | Default | Suggested for large migrations | Description |
|---------|---------|-------------------------------|-------------|
| `server_channels` | 200 | 500 | Maximum channels per server |
| `server_emoji` | 100 | 200 | Maximum custom emoji per server |
| `body_limit_size` | 20 MB | 50 MB | Maximum request body size for uploads |

Add these to your `Revolt.overrides.toml`:

```toml
# Revolt.overrides.toml
[features.limits.global]
server_channels = 500
server_emoji = 200
body_limit_size = 50_000_000  # 50 MB in bytes
```

Restart your Stoat instance after editing the file.

Stoat v0.15.7 defines this table as
[`[features.limits.global]`](https://github.com/revoltchat/backend/blob/5fb97ec4e7fd2f37fab38c834d3c354914ef4589/crates/core/config/Revolt.toml#L233-L255),
including `server_channels`, `server_emoji`, and `body_limit_size`.

!!! warning "Restart required"
    Configuration changes do not take effect until you restart the Stoat services. Do this before starting the Ferry migration.

!!! tip "Tell Ferry about raised limits"
    After raising server limits, also pass `--max-channels 500 --max-emoji 200` to `ferry migrate` so Ferry knows to respect the higher ceiling.

!!! tip "Verify with a dry run"
    After configuring your self-hosted instance, run `ferry migrate` with `--dry-run` to validate structure mapping before committing to a full migration. This exercises all phases without making any API calls.

---

## Autumn File Storage

Autumn is Stoat's file storage service. Uploaded attachments and emoji are stored here. Ferry uploads them to Autumn automatically. Author pictures are not stored in Autumn: each message links to the author's picture on Discord's own picture servers.

Autumn supports two storage backends:

- **Local filesystem**: files stored directly on the server. Simple to set up, limited by disk space.
- **S3-compatible storage** (Minio, AWS S3, Backblaze B2, etc.): better for large migrations with many GB of media.

For migrations with 10+ GB of media, an S3-compatible backend is recommended. Check the Stoat self-hosting documentation for Autumn configuration details.

Server banners are automatically migrated when a Discord token is provided. The banner is downloaded from Discord's CDN and uploaded to Autumn (6MB limit).

---

## Performance Tuning

For powerful self-hosted instances, you can increase concurrency to speed up migrations. The circuit breaker (5 consecutive failures → 30s pause) provides safety regardless of concurrency level.

| Setting | Default | Description |
|---------|---------|-------------|
| `max_concurrent_channels` | 3 | Channels processed in parallel during the message phase |
| `max_concurrent_requests` | 5 | Total concurrent API calls across all channel workers |

These two settings interact: with 3 channels and 5 API slots, each channel averages ~1.7 concurrent calls. Both are adjustable since v2.7.0; try 6 concurrent channels and 12 concurrent requests on a powerful self-hosted instance:

```bash
ferry migrate --export-dir ./export \
  --stoat-url https://stoat.example.com \
  --max-concurrent-channels 6 --max-concurrent-requests 12
```

Ferry reads `STOAT_TOKEN` from the environment, which keeps the token out of your shell history. See [Token security](cli-reference.md#environment-variables).

In the GUI, the same settings live under Advanced Options → **Speed**. Monitor your Stoat server load and reduce the values if you encounter frequent 429 errors. Ferry warns if you raise them while targeting the official `api.stoat.chat` (where they usually make runs slower, not faster).

---

## Ferry GUI Storage Secret

The Ferry GUI uses a storage secret to persist non-sensitive session settings (such as your Stoat API URL) between page navigations. Tokens are never part of this; they are held in memory only and are never written to disk. By default, a random secret is generated each time Ferry starts.

To persist settings across restarts, set the `FERRY_STORAGE_SECRET` environment variable:

```bash
export FERRY_STORAGE_SECRET="your-random-secret-here"
```

This is optional. If not set, Ferry will work fine but you will need to re-enter your settings if the GUI process restarts.

---

## Account Age

Stoat may apply stricter limits to newly created accounts. Use an established account (your own personal account that you have been using for a while) rather than a brand-new account created just for the migration.

!!! tip "Server owner is best"
    Running Ferry with the server owner's token avoids nearly all permission-related issues. The owner automatically has all permissions on all channels. This matters most for `ferry repair`: another account can lose its own right to manage a channel partway, and the channel then stays too closed until the owner repairs it. Remember: Ferry uses your regular user token, not a bot token.

---

## Permissions

Stoat does not have an "Administrator" permission that grants everything at once. Permissions must be granted individually. There is no shortcut.

If you are running Ferry with an account that is not the server owner, that account's role must have the following permissions on the server and on each channel.

**Core set**: always required on the Ferry account's own role (`FERRY_MIN_PERMISSIONS = 1,022,361,624`, see the [pre-flight checklist](pre-flight-checklist.md#4-grant-the-required-permissions) for the authoritative bitmap). Older Ferry versions also wrote these bits to the server default; since 2.41.6 they belong to the account alone (#957):

| Permission | Required for |
|------------|-------------|
| ManageRole | Displaying original author names with colours |
| ManageCustomisation | Uploading custom emoji |
| ViewChannel | Reading channels |
| ReadMessageHistory | Reading message history |
| SendMessage | Sending messages |
| ManageMessages | Pinning messages |
| SendEmbeds | Sending embed content |
| UploadFiles | Uploading attachments |
| Masquerade | Showing each message under its original Discord author's name and avatar |
| React | Adding reactions |

When an existing-server migration sends mapped role mentions, grant `MentionRoles` to Ferry's assigned role in the receiving channels. Do not grant it through the server default, which applies to every member.

When the export contains `@everyone` or `@online`, grant `MentionEveryone` to Ferry's assigned role in the receiving channels. Stoat refuses any message with either word from an account that lacks it. Do not grant it through the server default, which applies to every member.

If a non-owner migration restores channel slowmode, grant `BypassSlowmode` to Ferry's own role.
It lets Ferry send the restored messages without waiting for each channel cooldown. Do not put it
on the server default, because that default applies to every member.

**Existing-server extras**: needed when Ferry migrates into a server it did not create (`--server-id`), so the Ferry account has to construct the structure the server owner would otherwise already own:

| Permission | Required for |
|------------|-------------|
| ManageChannel | Creating and editing channels on a server Ferry does not own |
| ManageServer | Editing server settings and categories on a server Ferry does not own |
| ManagePermissions | Setting channel permission overrides on a server Ferry does not own |

The simplest approach is to use the server owner's token and avoid this list entirely; the owner has every permission automatically, in both cases.

---

## Voice Channels

!!! warning "Voice depends on the instance"
    Voice channels require the voice service (LiveKit) to be enabled on the target Stoat instance. Run `ferry probe` before migrating to read the instance's advertised setting and test voice-channel creation. If a voice channel cannot be created, Ferry retries it as a text channel.

Verify the resulting channel types in the Stoat web interface after migration completes.

---

## See Also

- [Timestamp Preservation](timestamps.md): understanding how message timestamps work after migration, and an advanced workaround for self-hosted instances.
