# DiscVault

DiscVault is a local web interface for backing up a directory to writable Blu-ray discs. It compresses data with tar and xz, optionally encrypts it with GnuPG, splits it across discs, and verifies each disc after writing. Full backups, incremental chains, recovery, and Telegram notifications are supported.

## Quick start

You need Linux, Docker with Compose, a compatible Blu-ray writer, and blank BD-R or BD-RE media. BD-XL media requires a compatible drive.

1. Clone the repository and save this example as `compose.yaml` in the repository directory:

   ```yaml
   services:
     discvault:
       image: ghcr.io/royalmusicbeats/discvault:latest
       ports:
         - "3000:3000"
       devices:
         - "/dev/sr0:/dev/sr0"
       volumes:
         - type: bind
           source: ./data
           target: /data
           read_only: true
           bind:
             create_host_path: false
         - "./temp:/temp"
         - "./config:/config"
         - "./recovery:/recovery"
       restart: unless-stopped
   ```

   Edit the example for your system:
   - Set the `/data` mount to the directory to back up; it is read-only, but includes nested mounts.
   - Set the host drive path (`/dev/sr0`) to your optical drive.
   - Keep `temp`, `config`, and `recovery` private and outside the source. Allow space in `temp` for temporary backup and recovery files, and in `recovery` for restored files.
2. From the repository directory, create the default directories and start:

   ```sh
   mkdir -p data
   mkdir -m 700 -p temp config recovery
   docker compose -f compose.yaml up -d
   ```

3. Open <http://localhost:3000>. Insert a blank disc, choose a size limit and optional passphrase, and start the backup. Follow the prompts for subsequent discs.

The example pulls the published image and exposes port 3000 on all host interfaces. The repository's [docker-compose.yml](docker-compose.yml) instead builds locally; edit its drive and mounts before running `docker compose -f docker-compose.yml up --build -d`.

**Security:** The app has no login, and HTTP does not protect passphrases. Never expose it to the internet; use a trusted network, firewall, SSH tunnel, or secured HTTPS proxy with access controls. Protect the source, temp, config, and recovery directories. The config database contains unencrypted filenames, including for encrypted backups; Telegram tokens are also stored unencrypted. Keep your encryption passphrase safe: without it, encrypted backups cannot be recovered.

## Backup and recovery

- Use a stable filesystem snapshot or stop writes while backing up. Writing can destroy data on a disc, including apparently blank rewritable media. Do not remove discs while writing or verifying.
- In **Recovery**, insert disc 1 of the desired set and follow the prompts. Restored files are placed under `recovery/recovered-*/files`, without overwriting the source. Temporary files may be owned by root. Only recover trusted backups; checksums detect corruption, not tampering.
- Incremental chains require every predecessor set and the same passphrase throughout. They reject links, special files, non-UTF-8 names, and unsupported directory renames. The config database is needed to extend chains, but full recovery remains possible without it.
- Test restores and keep additional independent backups. Do not stop the container during a job; a forced stop can leave temporary files behind.

Configure optional Telegram notifications in **Settings**. See the [full guide](GUIDE.md) for capacity planning, incremental limitations, Telegram setup, security, and manual recovery of older full backups.

## Issue branches

When an issue is opened or reopened, GitHub Actions creates a branch named `issue-<number>-<title-slug>` from the current default branch. If that branch already exists, it is left unchanged. Branches are not automatically deleted when an issue closes, so unfinished work is preserved; delete a branch when it is no longer needed.
