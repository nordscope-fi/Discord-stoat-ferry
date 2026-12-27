# GUI Walkthrough

This guide walks through every screen of the Discord Ferry web interface. Ferry runs a small local web server when you launch it, no data ever leaves your machine.

!!! info "Launching the GUI"
    On **Windows**, double-click the downloaded `Ferry-windows-x86_64.exe`. On **macOS**, open **Ferry.app** (see [Installation](../getting-started/install.md) if macOS blocks it the first time). On **Linux**, run `ferry-gui` in a terminal.

    The downloaded Windows and macOS apps draw their own window and do not launch a browser. A `pipx` install has no window toolkit bundled, so `ferry-gui` opens your browser instead.

    Either way, `http://localhost:8765` reaches the same interface while Ferry is running.

    If the window cannot be drawn on your machine, Ferry says so in the window and opens your browser instead. Set `FERRY_NO_NATIVE=1` to skip the window from the start. See [Troubleshooting](troubleshooting.md#ferrys-window-says-it-could-not-be-drawn-and-your-browser-opens).

---

## Setup Screen

The first screen collects the information Ferry needs before it can begin. Ferry has two modes, **1-Click Migration** (default) and **Offline mode**.

<!-- screenshot: setup screen with all fields visible -->

### 1-Click Migration (default)

In this mode, Ferry downloads and runs the Discord server export tool, DiscordChatExporter (DCE), for you automatically.

**Discord token**, paste your Discord user token (masked input). Click "How to find these?" for step-by-step instructions.

**Discord server ID**, paste the server ID (right-click the server name in Discord > Copy Server ID).

**Terms of Service disclaimer**, check the checkbox to acknowledge that using a user token may violate Discord's Terms of Service.

**Stoat API URL**, select Official (`https://api.stoat.chat`) or enter your self-hosted domain.

**Stoat user token**, paste the token you copied from your browser's developer tools (masked input). See [how to find it](../getting-started/setup-stoat.md#2-get-your-stoat-user-token). No bot or app creation needed, this is a key your browser already has.

### Offline Mode ("I already have exports")

Toggle **"I already have exports"** to switch to offline mode. The Discord token and server ID fields are replaced with:

**Export folder path**, paste or browse to your DCE export folder. The folder should contain one or more `.json` files and a `media/` subfolder.

!!! warning "Media folder required"
    If you exported without the `--media` flag, attachments will not migrate. Re-export with `--media` before continuing.

An export folder does not say who can see each channel. If Ferry has no saved permission
details for the server, or the export has threads, **Start Migration** on the Validate screen
asks for your Discord token before anything is created on Stoat. Ferry keeps the token in
memory and clears it when the migration ends.

### Advanced Options

Click **Advanced Options** to expand the following settings. Defaults are safe for most migrations.

| Option | Default | Description |
|--------|---------|-------------|
| Rate limit (seconds) | 1.0 | Delay between messages. Range 0.5–3.0. Lower is faster but risks hitting Stoat's speed limit on how fast data can be sent. |
| Skip messages | Off | Import server structure only (channels, roles, categories). No messages will be sent. |
| Skip emoji | Off | Do not upload custom emoji. |
| Skip reactions | Off | Do not add message reactions. |
| Skip threads | Off | Do not migrate threads or forum posts. Useful when approaching the 200-channel limit. |
| Thread strategy | Flatten | How to handle threads and forum posts. **Flatten** (default) creates a dedicated channel for each thread. **Merge** appends thread messages into the parent channel. **Archive** writes local markdown files to `<selected output directory>/threads/<parent channel>/<thread>.md`; it posts nothing to Stoat. The default output directory is `~/.discord-ferry/ferry-output`. |
| Dry run | Off | Run all migration phases without actually contacting the Stoat server. Useful for validating your export before committing to a full migration. |
| Existing server ID | *(empty)* | Paste a Stoat server ID to migrate into a server you have already created, rather than creating a new one. |
| Server name | *(empty)* | Name for the new Stoat server. Defaults to the Discord server's name. |

Below these, three labelled groups hold the tuning settings:

**Speed**

| Option | Default | Description |
|--------|---------|-------------|
| Concurrent channels | 3 | Channels migrated in parallel. Raise only on self-hosted instances, the GUI warns if you raise it while targeting the official service. |
| Concurrent API requests | 5 | Total concurrent API calls across all channel workers. Same self-hosted caveat. |
| Discord export workers | 1 | DiscordChatExporter channels exported in parallel before migration. It does not change Ferry's migration channels or API requests. |

**Content**

| Option | Default | Description |
|--------|---------|-------------|
| Reaction mode | Text | **Text** appends a reaction summary to each message (fast). **Native** adds per-emoji reactions via the API (slow, Stoat caps 20 per message). **Skip** drops reactions. |
| Min thread messages | 0 | Exclude threads with fewer messages than this (0 = include all). Useful for servers with hundreds of low-activity threads. |
| Skip author pictures | Off | Do not look up author pictures; migrated messages show no author picture. |

**Safety**

| Option | Default | Description |
|--------|---------|-------------|
| Checkpoint interval | 50 | How often migration state is saved (every N messages). Lower = safer but more disk I/O. |
| Validate after migration | Off | After migration, verify every channel, role, category and emoji by ID (same as `ferry check`; results in `state.json`). |
| Incremental | Off | Reuse a prior migration and send new messages. Ferry requests a shorter export only after it proves current coverage; otherwise it runs a full export. Cannot be combined with Resume. |
| Force unlock | Off | Continue when Ferry cannot take the server lock, and override a stale lock. Applies to the next run only. |

!!! tip "Running into 'Too Many Requests' errors?"
    That error (code 429) means Stoat is asking Ferry to slow down. Increase the rate limit slider to 2.0 or 3.0 seconds. This slows the migration but eliminates the errors.

### Check Connection

Click **Check connection** to test your settings before you continue. Ferry sends nothing until you click. It reports one line per check: the Stoat address, the Stoat token, and, when you entered them, the existing server and the Discord token and server. Each line is passed, failed, a warning, or skipped. A failed check does not stop you from continuing; the Validate screen still runs its own checks.

The Stoat address must be a plain `http://` or `https://` address with a server name. An address
with `?`, `#`, a login name or a space is refused with a message saying what to remove, here and on
every tool page.

If you are not the owner of an existing server, the rights line shows a warning, because Ferry cannot confirm another account's rights from the setup screen. Owning the server is the supported setup. A server ID that is not a valid id is rejected before anything is sent.

### Continue Button

Click **Continue** when all required fields are filled. In 1-Click mode, Ferry moves to the Export screen. In offline mode, Ferry parses your export locally and moves to the Validate screen.

---

## Validate Screen

Ferry has parsed your export and is showing you a summary before anything is sent to Stoat.

<!-- screenshot: validate screen showing counts table and warnings list -->

### Source Server Info

The server name and export date from the DCE export appear at the top of the screen.

### Counts Table

| Item | What it counts |
|------|----------------|
| Channels | Text, voice, and announcement channels |
| Categories | Channel categories (groupings) |
| Roles | Server roles |
| Messages | Total messages across all channels |
| Attachments | Files and images attached to messages |
| Custom emoji | Server-specific emoji |
| Threads | Forum posts and threaded conversations |

### Warnings List

Any issues found during parsing are listed. Amber entries are informational. A red entry needs your acknowledgement before the migration can start. Common warnings:

- **Mentions written as plain text** (red). One entry per export file, carrying a count: those messages have mentions written as plain text instead of raw IDs, so they will arrive as text, with no link back to the user. See [Mentions written as plain text](troubleshooting.md#mentions-written-as-plain-text) for what to do about it.
- **Attachment files missing**, one or more attachment files were not found locally. Those files will be skipped.
- **Channel limit may be exceeded**, the combined channel and thread count exceeds 200.
- **Emoji limit will be reached**, the server has more than 100 custom emoji. Only the first 100 will be migrated.

!!! info "Warnings and acknowledgement"
    Amber warnings need no action, and the migration proceeds with them. When the mentions warning
    is present, its full explanation appears above the buttons alongside a checkbox, **I understand,
    migrate anyway**. Ticking that box is the only thing that enables **Start Migration**. The tick
    does not persist: press **Back** and return to this screen, and the box is clear again.

    A hard failure such as "No valid DCE JSON files found" stops the screen before the status is
    drawn, so it never appears as a colour here.

### Estimated Time Remaining (ETA)

Based on your message count and the rate limit you chose, Ferry shows an estimated duration. Long migrations should be left to run overnight.

### Overall Status

- **Green**, "Export looks good". No warnings were found.
- **Amber**, "Warnings present, review before migrating". Read the warnings above, then proceed.
- **Red**, "Acknowledgement needed before migrating". Tick **I understand, migrate anyway** to enable **Start Migration**. Red on this screen means acknowledgement is needed and nothing else.

Use the **Back** button to return to the Setup screen and adjust settings, or click **Start Migration** to begin.

---

## Export Screen (1-Click Mode Only)

This screen appears only when you use 1-Click Migration. Ferry downloads and runs DiscordChatExporter automatically.

<!-- screenshot: export screen showing progress -->

### What Happens

Ferry runs through three steps automatically:

1. **Token validation**, confirms your Discord token works via the Discord API.
2. **DCE download**, if DiscordChatExporter is not cached locally, Ferry downloads the correct version for your operating system.
3. **Channel export**, DCE exports all channels, threads, and media from your Discord server. Progress is shown per-channel.

### Cached Exports

If Ferry detects cached export files from a previous run, it shows a summary (file count and total size) and offers two choices:

- **Use Cached**, skip re-exporting and go straight to validation.
- **Re-export**, discard cached files and export fresh.

For incomplete or older permission evidence, select the existing export and output context,
enter the **Source Discord token**, and choose **Refresh source permissions**. This refreshes
source metadata without re-exporting or contacting Stoat. The source token field is cleared
when refresh ends. Follow [permission recovery](earlier-migrations.md#recover-channel-access-before-continuing)
before continuing; **Use Cached** does not bypass the access check.

This is useful when resuming after a crash or when you want to re-run the migration without re-downloading everything.

### DCE Runtime

Ferry downloads a self-contained DCE 2.48 command-line archive for the current operating system and processor. No separate Microsoft software runtime is required.

When the export completes, Ferry automatically moves to the Validate screen.

---

## Review Dialog

Before creating anything on Stoat, Ferry shows a confirmation dialog summarising what will be created.

<!-- screenshot: review dialog showing summary table -->

### What It Shows

The dialog displays a summary table:

| Item | Description |
|------|-------------|
| Roles | Number of roles to create (excluding @everyone) |
| Categories | Number of channel categories |
| Channels | Number of text and voice channels |
| Emoji | Number of emoji to upload |
| Messages | Total messages to migrate |
| Threads | Number of threads/forum posts |
| Permissions | Whether Discord permissions will be applied (Yes or No) |
| NSFW Channels | Number of age-restricted channels (shown only when there are any) |

### Warnings

If potential issues are detected, they appear below the summary:

- **Missing source permission evidence**, a migration without complete matching cached evidence stops rather than creating channels without proved access. A source refresh can recover missing evidence; unsupported rules still stop the operation.
- **Channel limit may be exceeded**, combined channel and thread count is close to or over 200
- **Emoji limit may be exceeded**, more than 100 custom emoji detected

### Actions

- **Proceed**, start creating the server on Stoat
- **Cancel**, return to the Validate screen without creating anything

!!! info "Why review before creating?"
    Server creation on Stoat is not easily undone. The review step lets you verify the scope of the migration before Ferry contacts the Stoat server. This is especially useful for large servers where mistakes are costly.

---

## Migrate Screen

The main migration screen. Ferry works through 13 sequential phases.

<!-- screenshot: migrate screen mid-migration showing phase indicators and progress bar -->

### Phase Indicator

The 13 phases are shown in order, with a checkmark as each completes:

1. **Export**, run DiscordChatExporter (skipped in offline mode)
2. **Validate**, confirm export is readable
3. **Connect**, verify Stoat credentials
4. **Server**, create or connect to the target server
5. **Roles**, create all server roles, then apply Discord permissions (translated to Stoat equivalents)
6. **Categories**, create channel categories
7. **Channels**, create all channels with NSFW flags, then apply per-channel permission overrides
8. **Emoji**, upload custom emoji
9. **Avatars**, look up each author's Discord picture once and save its link, so message sends never wait on Discord. Pictures need a Discord token (skip them with **Skip author pictures** under Advanced Options, or `--skip-avatars` on the CLI)
10. **Messages**, send all messages
11. **Reactions**, add message reactions (or, in the default `text` mode, no-op because reaction summaries were appended during Messages)
12. **Pins**, pin messages
13. **Report**, write summary report with post-migration checklist

### How incremental export decisions appear

When **Incremental** is selected under **Advanced Options > Safety**, the **Export** phase in the
Migrate screen's live log shows one of these notices:

- `Using bounded export with proven coverage` means Ferry proved that every current source and
  saved retry remains inside the requested range.
- `Using full export because current coverage is incomplete` means Ferry could not prove that a
  shorter export would be complete. The migration can continue with a full export.

Ferry writes 1-Click incremental results to Ferry-owned stages and checks them before any Stoat
changes. If a bounded result is unreadable, reports a failed channel, or does not match the current
source set, Ferry discards it and makes one fresh full export. A full export with valid files can
still report failed channels. Ferry warns and migrates those available files, but the partial result
cannot authorize a shorter later run or media reuse.

Media reuse is limited to a completed full export that still passes the server, metadata, failure,
and freshness checks. Choosing **Resume** after an interrupted 1-Click migration starts another
export before continuing. Offline mode keeps reading the selected export folder; Ferry does not
move, replace, or delete those files.

### Progress Bar

During the **Messages** phase, a per-channel progress bar shows how many messages have been sent in the current channel and how many remain. Up to 3 channels are processed concurrently by default, so the progress bar reflects the active channel workers simultaneously.

### Running Totals

A live counter in the top-right area shows:

- **Verified**, messages Ferry confirmed were delivered
- **Partial**, messages delivered with part of their content missing
- **Unresolved**, messages whose delivery Ferry could not confirm
- **Failed records**, messages still recorded as failed (the **Retry** tool resends them)
- **Errors**, messages or items that could not be migrated
- **Warnings**, non-fatal issues logged
- **ETA**, the estimated time remaining

### Live Log Stream

The lower half of the screen shows a scrolling log of activity. The log auto-scrolls to the latest entry. You can scroll up to review earlier entries.

### ETA Countdown

The **ETA** label at the right of the totals updates as messages are sent.

### Pause / Resume

Click **Pause** to temporarily stop the migration after the current message finishes. Click **Resume** to continue. Pausing is useful if you need to reduce load on your machine temporarily.

### Cancel

Click **Cancel** to stop the migration entirely. Ferry saves its state to disk before stopping. To continue later, re-launch Ferry with the same export folder. On the Migrate screen, Ferry will detect the previous migration state and offer a **Resume** or **Start Fresh** choice (or use `--resume` on the CLI).

!!! info "Stale resume flag"
    A resume flag written by a previous run can outlive its state file, for example if the
    output folder was deleted or moved. From v2.19.7 the GUI clears that flag on the spot and
    surfaces a specific error naming the missing state file, so the migration wizard opens
    fresh instead of failing with a generic `StateError`. Nothing on the server changes.

!!! warning "Do not close the browser tab during migration"
    Closing the tab while migration is running does not stop Ferry, it continues in the background. However, you will lose visibility into progress. Leave the tab open, or use the CLI if you need a more robust background process.

---

## Completion Screen

When all phases finish, the Completion screen shows a card with the error count. When a Discord
token was used, it also shows how many slowmode settings, voice user limits, and role icons were
applied.

<!-- screenshot: completion screen with summary card -->

For the full statistics (message counts, attachments, and the **fidelity score**, a 0–100 measure of migration quality), click **Open Report**. Two report files are saved to the `ferry-output/` folder:

- `migration_report.md`, a human-readable summary you can share with your community
- `migration_report.json`, a machine-readable report with full error details and ID mappings

### Rollback this migration

If you want to undo the migration, click **Rollback this migration**. Ferry shows a confirmation
dialog with the counts of channels, roles, custom emoji, and Ferry-owned categories it will delete
from the Stoat target server. Channels present on Stoat but missing from Ferry's state file are
listed as **untracked Ferry-suspect** channels. They may be remnants of a previous crashed
migration. You can select each one before proceeding.

Rollback is idempotent, if it's interrupted, just click the button again and it picks up where it left off. The migration's `state.json` and entity maps are preserved as a forensic audit trail; deletions are tracked in a separate `rollback_progress.rolled_back_ids` field.

!!! note "What rollback does not delete"
    Uploaded attachments and emoji images remain on Stoat's Autumn file store, Autumn has no public DELETE endpoint. The rollback summary reports the orphan count. The Stoat server itself is never deleted; rollback only removes what Ferry created inside it.

The same operation is available on the CLI as `ferry rollback --output-dir <path>`, see the [CLI reference](cli-reference.md#ferry-rollback) for full options.

### Verify and Repair

The completion card also has **Verify** and **Repair** buttons. Each opens the matching tool page (see [Tools](#tools)) with this migration's output folder already filled in. **Verify** runs a check and **Repair** recreates what the check found missing. The CLI equivalents are [`ferry check`](cli-reference.md#ferry-check) and [`ferry repair`](cli-reference.md#ferry-repair).

---

## Tools

Besides the migration wizard, the GUI has a set of tool pages. Open `/tools` in the app (for example `http://localhost:8765/tools` in a browser) to see the landing page, which lists every tool with a one-line description. Each tool is the GUI form of a command-line command, so the CLI reference covers the same options.

| Tool | What it does | Inputs | CLI equivalent |
|------|--------------|--------|----------------|
| **Check** | Verifies a finished migration against the live Stoat server and shows a verdict plus a per-item table | Stoat API URL, output directory | [`ferry check`](cli-reference.md#ferry-check) |
| **Repair** | Runs the check, then recreates what is missing and resends the messages a recreated channel held | Stoat API URL, output directory, original export directory, a **Dry run** box (ticked by default) | [`ferry repair`](cli-reference.md#ferry-repair) |
| **Retry** | Resends the messages that failed during a migration | Stoat API URL, output directory, original export directory | [`ferry retry`](cli-reference.md#ferry-retry) |
| **Probe** | Tests a live Stoat instance for file-size limits, the rate window, voice and webhooks before you migrate. The optional **Deep probe** uploads test files and leaves them behind in Stoat's file storage, so it needs a confirmation box | Stoat API URL, a throwaway test server ID | [`ferry probe`](cli-reference.md#ferry-probe) |
| **Blueprint export** | Turns a DCE export into a reusable server blueprint file | Export directory, output path, optional server name and metadata file, an overwrite box | [`ferry export-blueprint`](cli-reference.md#ferry-export-blueprint) |
| **Build** | Builds a Stoat server from a preset template or a blueprint file | Stoat API URL, a template or a blueprint file, optional server name | [`ferry build`](cli-reference.md#ferry-build) |
| **Validate** | Checks an export before you migrate and lists any warnings. Nothing is sent to Stoat | Export directory | [`ferry validate`](cli-reference.md#ferry-validate) |
| **Stats** | Summarises a past migration from its state file. It reads local files only and needs no token | Output directory | [`ferry stats`](cli-reference.md#ferry-stats) |
| **TLS check** | Shows which certificate authorities Ferry trusts and the proxy state | None | [`ferry tls-check`](cli-reference.md#ferry-tls-check) |

Tools that talk to Stoat need your Stoat token. If you are still signed in from the wizard, the page reuses that token. Otherwise it shows a token field.
