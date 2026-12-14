# DiscVault guide

For a quick start and a ready-to-edit Compose example, see the [README](README.md).

A local web interface for backing up a mounted directory across one or more writable Blu-ray discs. The service streams GNU tar through a selected single-threaded xz preset (levels 0–9 or extreme `-9e`, the default), optionally encrypts the archive with a passphrase using GnuPG symmetric AES-128/192/256, and splits it into numbered parts. Each part is written as an ISO 9660 image with xorriso, then read back and checked using SHA-256.

Independent full backups remain the default. Incremental chains are optional and have additional restrictions described below.

## Setup

Requires Linux, Docker with Compose, and a Blu-ray writer capable of the selected media (100 GB BD-XL needs a compatible drive). Edit `docker-compose.yml`:

Create the directories used by the default mounts with `mkdir -p data && mkdir -m 700 -p temp config recovery` before starting.

1. Replace `./data` with the absolute path of the directory to back up. It is mounted read-only at `/data`; everything under it is archived, including nested mounts.
2. Replace `./temp` (mounted at `/temp` in the container) with a **private** directory on a filesystem with enough free space for temporary files: the entire compressed archive plus one disc part and its ISO image (up to approximately the archive size plus twice the selected disc capacity). Do not put this directory inside the source. Temporary files are cleaned up on normal completion or failure, but may remain after a forced stop or container crash.
3. Replace the host side of `/dev/sr1:/dev/sr0` with your optical drive if necessary, for example `/dev/sr0:/dev/sr0`. The container needs read/write access to the drive. Stop host automounters or other programs using it.
4. `./config` is mounted at `/config` and stores persistent app settings. Keep it private and outside the source directory.
5. `./recovery` is mounted at `/recovery` and stores restored files under `recovered-*/files`. Keep it private and outside the source directory, with enough free space for the files being restored.

To run the container as a host user instead of root, set both `PUID` and `PGID` in the Compose environment to numeric IDs. For example, use `id -u` for `PUID` and the optical drive's group ID (from `stat -c '%g' /dev/sr1`, adjusting the device path as needed) for `PGID`. The configured user must own or have write access to the `temp`, `config`, and `recovery` host directories, read access to the source, and read/write access to the drive. Files created by the app are owned by `PUID`; the group is `PGID`. Leave both variables unset to retain the root default. Supplying only one ID or a non-numeric value stops the container with an error.

Start with `docker compose -f docker-compose.yml up --build -d` and open <http://localhost:3000> on the Docker host, or `http://YOUR-HOST-IP:3000` from an allowed computer. There is no login: anyone who can reach the port has full access.

Docker monitors the app's HTTP status endpoint and reports the container as `healthy` or `unhealthy` in `docker compose -f docker-compose.yml ps`. This checks web-server responsiveness, not disc or backup health; Docker does not automatically restart an unhealthy container.

The default port binding listens on all host IPv4 interfaces. Restrict access to trusted computers using your host or network firewall; Docker-published ports may bypass normal firewall rules, so verify your Docker firewall configuration. To bind to one specific host interface instead, set `BIND_ADDRESS` to its IPv4 address before running Compose, for example `BIND_ADDRESS=192.168.1.10 docker compose -f docker-compose.yml up -d`. If host port 3000 is occupied, set `HOST_PORT` to another port, for example `HOST_PORT=3001 docker compose -f docker-compose.yml up -d`.

In **Settings → Backup defaults**, optionally save a passphrase, choose AES-128, AES-192, or AES-256 (default), select the xz compression level, and choose whether verified discs eject automatically. Without a saved passphrase, backups are unencrypted. The default xz level is `9e`, which offers the strongest compression but can take longer and use more memory; lower levels are faster and may produce larger archives. Insert a blank disc, select the maximum part-size limit (25, 50, or 100 GB), confirm the warning, and start. The actual part size is adjusted to fit the detected disc space.

Public-key encryption is no longer available for new backups. If it was previously selected, review and explicitly confirm your backup settings before starting another backup. Without a saved passphrase, future backups will be unencrypted. Existing public-key-encrypted backups require manual GnuPG recovery with the matching private key.

Each set has an identifier, defaulting to the local date in day-month-year format (for example, `4-12-2026`). Change it if creating multiple sets on the same day. Every disc gets a unique ISO volume label and a `DISC-ID.txt` file showing the set identifier and its disc number, such as `Disc: 5 out of 6`. After each burn the service reads the full image back from the drive and compares its SHA-256 checksum with the original ISO; a mismatch or read error fails the job and the disc is not counted as verified. After verification, insert the next disc when prompted and select **Blank disc inserted — continue**. These identifiers are written onto the disc; they do not print or engrave a physical label. Monitor progress in the page; `docker compose -f docker-compose.yml logs -f` shows server logs. Do not stop the container during a job or remove a disc while it is being written or verified.

The Backup page shows history for jobs started after this feature was added, including the set ID, start date, verified disc count, and outcome. History persists in `/config/backup-history.sqlite3` (host `./config/backup-history.sqlite3`); protect and back up the config directory. Reusing a set ID creates a separate history entry, but using distinct IDs makes physical discs easier to distinguish. If the service restarts during a backup, its history entry is marked **Interrupted**. History cannot be reconstructed for earlier jobs, and a count may be conservative if a restart happens before a verification result is saved. The service must be able to write its history database to start a backup; errors saving history are shown separately in the job monitor. Run only one app instance against a config directory.

The job monitor shows phase elapsed time and, where byte progress is measurable, an estimated remaining time. Estimates are unavailable for phases without a reliable measurement. Its log contains the latest job's status messages (up to 500 entries) and is cleared by a new job or service restart. Cancel from the job monitor; temporary job files are removed on normal cancellation. If a disc burn is underway, it finishes and is verified before cancellation takes effect. Some other drive operations also need to finish first. A failed or interrupted write may leave a disc unusable, and a cancelled backup is not a complete set. Force-stopping the container can leave temporary files behind.

Automatic ejection after successful verification is enabled by default and can be changed permanently in **Settings → Backup defaults**. You can also eject the disc manually from **Settings → Drive** when no backup or recovery is running. An ejection error is shown separately; it does not undo a successful verification. Drive and media support for ejection varies.

## Incremental chains

Choose **Start a new incremental chain** for a full base, then **Add to an existing incremental chain** and select any completed chain set as its predecessor. Use a distinct set ID for every set in the chain and the **same passphrase** (or no passphrase) for every set. A chain can contain at most 1,000 sets; start a new base before that limit. An incremental archive contains changed data and directory deletion metadata, so it can be much smaller when most files are unchanged; it still needs at least one disc. The normal size estimate is for a full backup, not an incremental prediction.

GNU tar's snapshot, file fingerprints and predecessor information are committed to the config database only after every disc in the set has been written and verified. Failed, cancelled and interrupted sets cannot be selected as predecessors. Losing the config database prevents extending existing chains; it does **not** prevent full recovery from the discs. The private config database contains unencrypted filenames, file fingerprints, the tar snapshot and a salted passphrase verifier, even for encrypted backups; protect it. The disc's `RESTORE.txt` also exposes predecessor set IDs and archive hashes.

For safety, chain backups reject symbolic links, hard links (including links outside the source), special files and non-UTF-8 names. Unsupported GNU directory rename operations are rejected before burning; create a new base or independent full backup instead. Regular file additions, changes, deletions and renames are supported. Standalone full backups retain their existing behavior. The service hashes source files before and after archive creation and checks the archived and omitted files against the snapshot, which adds substantial read time and I/O. Still use a stable filesystem snapshot or stop writes: these checks cannot make a changing source atomic.

To recover a chain, start with disc 1 of the **desired final set**, then supply every requested predecessor from the base onward, including all discs of each set. Each archive and predecessor SHA-256 is checked, and chain metadata is stored inside the archives, independent of the config database. Missing or wrong discs remain at the prompt with an error; cancel if a required set is unavailable. The service reconstructs all layers in a private temporary directory, applies deletions, and only then publishes the recovered directory. Selective recovery also reconstructs the complete chain first and then copies the selection. The catalog describes the final snapshot, not merely files included in the incremental archive. Losing config loses the catalog, so selection is unavailable but full recovery remains possible.

For chain recovery, directory modification times are restored after the final layer. Directory permissions are sanitized: special bits and group/other write permissions are removed, and owner read/write/execute permissions are enabled. Ownership, ACLs and extended attributes are not restored by the web recovery.

Incremental discs use `backup.incremental.tar.xz[.gpg]` in `ARCHIVE.SHA256` and a marker that older recovery clients reject. **Do not extract an incremental archive as a standalone backup.** Use this chain-aware recovery software and every ancestor in order; the ordinary manual extraction commands below are only for independent full backups. External GNU incremental tar archives without this app's chain metadata are rejected. Keep the software, all discs and the passphrase together, and test recovery. Checksums detect corruption, not malicious tampering.

**Security:** The service has **no login or authentication**, and HTTP does **not** encrypt credentials or passphrases; anyone able to reach or observe the port can use the app or capture them. The default binding exposes HTTP on all host IPv4 interfaces, so use only a trusted network, restrict access with an appropriately configured firewall, and never expose the HTTP port to the internet. For encrypted remote access, use an SSH tunnel or a properly secured HTTPS proxy with access controls. Anyone who can reach the app has full access to it. Protect the host, config directory, source, temp, and recovery directories, and check any port forwards or firewall rules. A persistent backup passphrase is stored unencrypted in `/config/backup-settings.json` with mode 0600; anyone who can read the config directory can decrypt passphrase-encrypted backups. Use a strong passphrase and keep a separate copy; losing it makes symmetric-encrypted backups unrecoverable.

## Optional Telegram notifications

1. Create a Telegram bot with BotFather and send your bot a message (for a private chat, select **Start**). Find the numeric chat ID using the bot API's `getUpdates` response; for a channel, you can instead use its `@channelusername`. Do not share the bot token. For example, run this locally after sending the bot a message; it prompts for the token without displaying it:

   ```sh
   python3 - <<'PY'
   import getpass
   import json
   import urllib.request

   token = getpass.getpass("Bot token: ")
   with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getUpdates", timeout=10) as response:
       updates = json.load(response)["result"]
   ids = {str(message["chat"]["id"]) for update in updates
          for message in [update.get("message") or update.get("channel_post")]
          if message and "chat" in message}
   print("Chat IDs:", ", ".join(sorted(ids)) if ids else "No messages found; send the bot a message first.")
   PY
   ```
2. Open **Settings**, enter the bot token and chat ID, enable Telegram notifications, select the events you want to receive, and save. The bot must be permitted to post to the chosen chat, and the container needs outbound HTTPS access to Telegram.
3. Select **Send test notification** to check the saved token and chat ID. Save changes before testing. The test works even when job notifications are disabled.

Enabled notifications are automatic for backup and recovery. Settings and event selections are checked when a job finishes, so changes made during a job affect its notification. Disc-needed events send a reminder when a job is waiting for the next disc and repeat approximately every 15 minutes until continued or cancelled. These two event options default to enabled for existing settings, but still require Telegram notifications to be enabled.

Backup defaults persist in `/config/backup-settings.json` (host `./config/backup-settings.json`), including the optional passphrase, cipher, compression level, and automatic-ejection choice. Settings shows whether a saved passphrase is active; unsaved form changes do not change this status. The passphrase is not returned to the browser after saving, but is stored unencrypted in a private file (mode 0600); protect the config directory and its backups. To keep the current passphrase, leave both password fields blank. To replace it, enter and confirm a new one, or use **Generate passphrase** to create a 38-letter uppercase and lowercase Modhex-compatible passphrase locally in your browser. It can be entered in YubiKey Manager as a static password with the Modhex keyboard layout; this programs the selected slot and does not encrypt the passphrase on the key. Use **Copy passphrase** to save a separate copy securely before saving the settings; the clipboard may be accessible to other applications. If copying is blocked, select **Show passphrases** to copy it manually. Keep the original passphrases for existing backups; incremental chains require the same passphrase throughout. To remove the saved passphrase, select **Remove saved passphrase**.

Telegram settings persist in `/config/telegram-settings.json` (host `./config/telegram-settings.json`). The file is private to the container user (mode 0600), but the bot token is stored unencrypted; protect the config directory and its backups. Existing settings in `/temp/telegram-settings.json` are copied to `/config` if no settings file exists there; the old file is left in place and may still contain the token. After verifying the migrated settings, remove the old file if it is no longer needed. The token is not returned to the browser after saving. To replace it, enter a new token; to remove it, disable notifications and select **Remove the saved token**. Anyone who can reach the UI can change notification settings.

`TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` environment variables remain supported for direct container runs until settings are saved. The repository's `docker-compose.yml` does not pass these variables; configure notifications in **Settings**. If the variables are present, saving settings copies the effective token into the settings file and the saved settings take precedence. Completion messages contain the job type and outcome; disc reminders also contain the set ID and disc number. Neither includes passphrases, filenames, or error details. The web status reports delivery errors separately; a notification failure does not change the job outcome. Notifications are best-effort; failed completion messages are not retried. Restarting or stopping the service during a job can prevent delivery.

## Capacity and safety

The Backup and Recovery pages check drive access and free space in the working directory (`temp` on the host, mounted at `/temp`), both on page load and again before a job starts. Recheck after changing discs or freeing space. Backup preflight also checks the source and estimates work space using the uncompressed logical source size plus space for one part and its ISO. If free space is below that estimate, the page warns and asks for confirmation; compression may make the estimate overly conservative, while archive metadata, encryption, expanding compression, and changing files can make actual usage higher. It is not a guarantee of success. Recovery checks that the drive can read a disc, but cannot know the required extraction space in advance; allow room in `temp` for the archive, copied parts, and decrypted archive if applicable, and room in `recovery` for restored files. Drive or directory check errors must be resolved before starting from the UI.

The selected size is a conservative decimal limit (25, 50, or 100 billion bytes), not a promise that data of that size will fit. Compression depends on the data; already-compressed files may barely shrink. The part size is determined using the selected limit and the first disc's available space, reserving 32 MiB for ISO overhead and 1 MiB for write alignment. Every ISO is checked against the selected limit and each disc's actual free space before writing. If a later disc is too small or not blank, insert a suitable replacement and continue. All discs in a set must be large enough for the chosen part size.

The initial disc estimate counts the uncompressed logical sizes of regular files in the source and divides by the selected decimal capacity (at least one disc). It does not account for compression, hard links, archive or filesystem overhead, encryption, or the actual media capacity, so it is only a planning estimate. Recalculate after source data changes. Once the archive is ready, the graphic shows the actual disc count and marks each disc after it has been written and verified. Progress is not persistent: restarting the service interrupts the job, and an interrupted set must be started over on fresh blank discs.

Only media reported by xorriso as blank BD-R or BD-RE are accepted. A disc reported as blank may still contain non-ISO data, especially on rewritable media; **writing can destroy it**. Always use expendable media. The capacity and blank state are checked again immediately before burning, but don't swap discs or use the drive concurrently. A failed/interrupted burn can leave a disc unusable. Test restores and keep additional independent backups; a successful read-back is not a guarantee of long-term media integrity. Files changing during backup can cause errors or an inconsistent backup; use a filesystem snapshot or stop writes first.

## Restore

For backups containing `DISC-ID.txt`, open **Recovery** in the web interface, insert disc 1, enter the original passphrase if encrypted, and start. Previously created public-key-encrypted backups require manual GnuPG recovery with the matching private key. For an incremental chain, insert disc 1 of the desired final set first and then follow the predecessor prompts as described above. The recovery monitor identifies the exact set and next disc to insert; select the continue button after inserting it. If a later disc is wrong or unreadable, the same prompt remains visible so you can insert the correct disc and retry. The service checks each disc's set identifier and part checksum, then verifies the complete archive checksum before decrypting and extracting it to a new `recovered-*/files` directory under the configured `./recovery` host directory. The source is not overwritten. The recovery directory is private and owned by the container user (root with the default configuration), so accessing it on the host may require administrator privileges. The `temp` filesystem needs space for the assembled archive, each copied disc part and, for encrypted backups, a temporary decrypted archive. The recovery filesystem needs space for the restored files; selective chain recovery also needs room for the reconstructed tree and selected copy. Chain recovery retains all assembled archives and decrypted copies in `temp`. Temporary data may remain after a forced stop or container crash. Extraction uses Python's data filter: unsafe paths, links outside the destination, special files, and some metadata are not restored. Only recover trusted backups: checksums detect corruption but do not authenticate the discs. Recovery progress is not persistent; restarting requires starting again.

For backups created with the catalog feature, search the Recovery page's catalog and select files or folders from one completed backup, or leave the selection empty to restore the full set. Folder selections include descendants. Insert the matching set; its archive checksum must match the selected catalog. All discs are still needed and verified, because the archive is compressed as a whole. A selected link whose target is not included may fail extraction; recover its target too or restore the full set. The searchable catalog is stored alongside history in `/config/backup-history.sqlite3`; **filenames and directory names are not encrypted even when the backup is encrypted**. Earlier backups are not indexed, but can still be recovered in full. Losing the config database also loses the catalog, not the backup data on the discs.

For independent full backups on older discs without `DISC-ID.txt`, or to restore those full backups manually:

Mount each disc on a Linux system with `gpg`, `xz`, and GNU `tar` installed. Copy all `backup.part*` and `SHA256SUMS.*` files from every disc, plus `ARCHIVE.SHA256` from any disc, into a new empty writable directory. Run the following there, stopping if either checksum verification fails:

```sh
sha256sum -c SHA256SUMS.*
# For unencrypted backups, use backup.tar.xz as the output name instead.
cat backup.part* > backup.tar.xz.gpg
sha256sum -c ARCHIVE.SHA256
# For symmetric encryption, enter the original passphrase. For OpenPGP, connect the
# YubiKey and use a host GnuPG installation with the matching private key:
gpg --output backup.tar.xz --decrypt backup.tar.xz.gpg
mkdir restored
tar --extract --xz --file backup.tar.xz --directory restored
```

For a privileged restore of Linux ownership, ACLs and extended attributes, add `--numeric-owner --same-owner --acls --xattrs` to the tar extraction command. Restore only trusted archives and inspect the destination before extracting. The archive stores the contents of the source directory under `.`.

Older single-disc backups contain `backup.tar.xz` or `backup.tar.xz.gpg` and `SHA256SUMS` directly. For those discs, copy those files and run `sha256sum -c SHA256SUMS` before decrypting (if needed) and extracting.
