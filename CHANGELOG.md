# Changelog

All notable changes to this project are recorded here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

History before this fork lives in the upstream projects and is not reconstructed here.

## [Unreleased]

## [0.2.0] - 2026-12-29

### Added

- **`ALLOWED_HOSTS` accepts names with underscores**, such as a Docker service name like `boxspring_app` that a reverse proxy passes on as the host. Only the names you list are let in, as before.

- **API tokens for scripts.** Create one while signed in with `POST /api/tokens` or from the command line with `python -m app.cli token create --name NAME --scope read|run|admin`, and send it as `Authorization: Bearer nha_...`. The token is shown once and only a hash of it is stored. `read` can look at runs, settings and the system page, `run` can also queue and cancel runs, and `admin` can also change settings and the nhentai API key; an admin token needs your current password to create. Tokens expire after 90 days unless you pick another length with `--expires-days` or `expires_days`, can be listed and revoked at once (`token list`, `token revoke ID`, or `DELETE /api/tokens/{id}`), and can never manage accounts, sessions or other tokens.

- **The Docker container refuses to start instead of running wrong.** A `PUID` or `PGID` that is not a whole number from 1 to 2147483646 (no leading zeros) stops it, while leaving either unset or empty uses 1000, and so does a volume folder that `PUID`:`PGID` cannot write: the message names the folder and the `chown -R` that fixes it. I never change the owner of your folders for you.
- **The compose file drops every Linux capability except the two needed to switch to `PUID`:`PGID`**, and turns on `no-new-privileges`, so nothing in the container can gain more rights later.

- **A Docker image you build yourself with `docker compose up -d --build`** from the included `docker-compose.yml`. The server listens on port 8000 inside the container and the compose file publishes it as `8000:8000`, so the API answers at `http://<your server>:8000` (there is no web page yet). It keeps the Rust image's folders (`/app/config`, `/app/db`, `/app/log`, `/app/hentai`), so the same volume lines work. It runs as `PUID`:`PGID` (default 1000:1000, never root) and creates files with `UMASK` (default 022). Before the first start, put your own folders in the volume lines, create them and give them to `PUID`:`PGID`, for example `chown -R 1000:1000 /path/to/boxspring /path/to/hentai_library`. The Rust image ran as root, so do the same for its old folders and files. Leave `HOST` at its default in Docker, because the health check asks the server on 127.0.0.1 inside the container. With plain `docker run` instead of compose, add `--stop-timeout 45` so a running download gets time to stop cleanly. Docker reports the container healthy once `/api/health` answers. Give `NHENTAI_API_KEY` as an environment variable; nothing secret is built into the image.
- **Claiming a new Docker install.** The first start logs `setup code written path=/app/db/setup-code.txt`; the code is in `setup-code.txt` in your database folder, or `docker exec -u 1000:1000 boxspring cat /app/db/setup-code.txt`. Locked out later? `docker exec -it -u 1000:1000 boxspring python -m app.cli user reset-password` (use your own `PUID`:`PGID`, so nothing in the volumes ends up owned by root), or pipe the password in with `-i` and `--password-stdin`.
- **Set `ALLOWED_HOSTS` in Docker.** The server has to listen on `0.0.0.0` inside the container for the published port to work, so every start warns that it serves plain HTTP and, until you set `ALLOWED_HOSTS` to the names and addresses you open it by, that it accepts any host name. Behind a reverse proxy, also set `TRUSTED_PROXIES` to the proxy's address. Both are in the compose file as commented examples. I recommend keeping it on your own network or reaching it over a VPN, not putting it on the internet.

- **Every start warns** when `HOST` is beyond this computer (plain HTTP, and with a proxy, clients on your network can go around it), when any host name is accepted, and when `TRUSTED_PROXIES` is set without `ALLOWED_HOSTS`. A refused host name is logged with a hint to add it to `ALLOWED_HOSTS`, once per name and for the first 10 names only. A request that arrives with forwarding headers while `TRUSTED_PROXIES` is unset, or from an address that is not in it, logs one warning, because the server then sees every client as the proxy.

- **The server can listen beyond this computer.** Set `HOST` to `0.0.0.0` for every IPv4 address, `::` for every IPv6 address (IPv6 only, so use `0.0.0.0` if you want IPv4), or one address of your own. It still speaks plain HTTP, so anyone on your network could read your password and cookies; I recommend keeping it on your own network, or reaching it over a VPN, and not putting it on the internet. If you do put it online, put it behind an HTTPS reverse proxy with `TRUSTED_PROXIES` and `ALLOWED_HOSTS` set; through a proxy, the server answers only to `127.0.0.1`, `localhost`, `[::1]` and the names in `ALLOWED_HOSTS`.
- **`ALLOWED_HOSTS` lists the names the server answers to**, as a comma-separated string or a TOML list, for example `archive.example.com` or `*.example.com`. `127.0.0.1`, `localhost` and `[::1]` always work. Names with a port, a bare `*` or non-ASCII letters (write those in punycode) stop the app with exit code 2. With `TRUSTED_PROXIES` set it never accepts other names, so requests through the proxy are refused until `ALLOWED_HOSTS` names the host the proxy forwards. Leave both unset with `HOST` beyond this computer and any name is accepted. That lets a web page you visit reach the server through your browser, so set `ALLOWED_HOSTS` to the names you use.
- **`TRUSTED_PROXIES` names your reverse proxy** by IP address or network, for example `10.0.0.2` or `10.0.0.0/24`. The server trusts `X-Forwarded-For` and `X-Forwarded-Proto` from those addresses only, so sign-in limits count each real client and cookies are marked Secure over HTTPS. Host names, `*`, `0.0.0.0/0` and `::/0` are refused. Both keys come from the environment or `config/.env` only, never the API.

- **Logs are written to files.** Everything goes to `log/server.log` (10 MB, 5 old files kept), and each run the server starts, and each command line download, gets its own `log/runs/{id}.log`, removed together with the run's history. `LOG_PATH` moves the folder. If the folder cannot be written, the app stops with a message instead of running without logs.

- **The server now needs a login.** The first time it starts with no account, it writes a one-time setup code to `setup-code.txt` next to the database (only you can read the file) and logs where the file is, never the code. Send that code with the username and password you want to `POST /api/setup` and that account is created and signed in; after that the code is gone and setup answers 404. Every later start with no account writes a new code. There is no default password and nothing is read from the environment. You can also create the account from the command line with `python -m app.cli user create NAME`. Sign in with `POST /api/session` (tick remember me to stay signed in for up to 30 days as long as you use it at least once a week, otherwise sessions end after an hour idle or a day at most), see and end your sessions under `/api/sessions`, and change your password with `PUT /api/account/password`, which signs out every other session. Locked out? `python -m app.cli user reset-password` sets a new password and signs out every session, even while the server is running; add `--revoke-tokens` to revoke your API tokens too. Passwords are asked twice on the terminal, or read from standard input with `--password-stdin` (for `docker exec`), never taken from the command line.

- **A web API you can run with `python -m app.cli serve`.** It queues metadata and download runs (gallery ids or tag searches), shows each run's progress, counts and log, cancels a run (a tag search stops before its next page of results, a download before its next page, a metadata run before its next gallery), and lets you read and change the settings. Runs go through one queue, one at a time, and share one set of rate limits. A metadata fetch from the command line can still run beside the server, but it paces itself separately, so keep those small while the server is busy. It listens on `HOST` and `PORT`, 127.0.0.1 and 8000 unless you change them. A download from the command line refuses to start while the server uses the same database; queue it through the API instead.

- **Two-factor sign-in with an authenticator app.** Turn it on with `POST /api/account/totp`, which hands back a secret and an `otpauth://` address for your app (shown once), then confirm with `POST /api/account/totp/confirm` and your current password plus the first 6-digit code. From then on signing in takes your password and a code in the same request; without one the answer is 401 with `"code": "CODE_REQUIRED"`. Each code works once, and codes from 30 seconds either side are accepted. The codes depend on the time, so keep the server's clock right (NTP, which most systems run already); a clock more than about 30 seconds off can make codes fail. `GET /api/account/totp` shows whether it is on, and `POST /api/account/totp/disable` turns it off with your password and a code.
- **Recovery codes.** Turning two-factor on gives you 10 recovery codes, shown once, so save them somewhere safe. Each one signs you in once in place of an authenticator code (case, spaces and dashes don't matter), and only a hash of each is stored. `POST /api/account/recovery-codes` with your password and a code replaces them all with a new set.
- **With two-factor on, changes need a code too.** Changing your password and creating an admin API token ask for a code beside your current password. Turning two-factor on or off and replacing the recovery codes sign out every other session, like a password change does.
- **After 100 wrong or missing codes in a row, authenticator codes stop working** for that account, and the log says so. Sign in with a recovery code, turn two-factor off with your password and another recovery code, then set it up again. A wrong or missing code also counts toward the usual sign-in slowdown.
- **`python -m app.cli user reset-password --disable-totp`** turns two-factor off and deletes the recovery codes along with the password reset. It is the only way to turn it off without a code, for when your phone and your recovery codes are both gone.

### Changed

- **Settings now live in the database.** The first start copies them from `config/.env` and the defaults, and after that the app's stored values are used, so changing `config/.env` later no longer changes a setting that is already stored. An environment variable still wins over the stored value on every start, with a warning naming it. The nhentai API key is stored in the database too. `DATABASE_PATH`, `LOG_PATH`, `HOST`, `PORT`, `ALLOWED_HOSTS`, `TRUSTED_PROXIES`, `ACCESS_LOG` and `DEBUG` are only ever read from the environment or `config/.env`. New settings: `FOLLOW_FOLDER_SYMLINKS` (default true; set it to false to refuse any symlinked folder that leads out of the library) and `HISTORY_KEEP_DAYS` / `HISTORY_KEEP_RUNS` (90 days and 500 runs, whichever keeps more).

- **With an API key set, the higher rate limits only apply once nhentai accepts the key.** The command line checks it at the start of each run and the server checks it when it starts and whenever the key changes; until then requests are paced at the anonymous limits. When nhentai answers 429, every request waits out the pause together, honouring nhentai's Retry-After up to 5 minutes, and after a block all requests stop for 30 minutes.

- **Once you run this version, versions 0.1.0 and 0.1.1 can no longer open your database.** It adds tables for the stored settings, the run history and the account with its sessions and API tokens. The Rust version still opens it as before, since its own tables are not touched. From now on the app also refuses a database that a newer version of it has upgraded, instead of opening it without what that version added, such as the login. Copy `db.sqlite` (with its `-wal` and `-shm` files, if there are any) before the first start of 0.2.0 if you might want to go back to 0.1.x, because the upgrade can't be undone.
- **Nothing downloads on a schedule.** The Rust version's server mode searched `NHENTAI_TAGS` again every `SLEEP_INTERVAL` seconds. This version only runs what you queue through the API or start from the command line, and `SLEEP_INTERVAL` does nothing for now.

### Security

- **Passwords are stored with scrypt** at OWASP's recommended strength, each with its own salt, and are upgraded to stronger settings the next time you sign in if I raise them. A password has to be 15 to 256 characters; it can't be your username, contain the app's name, be one character repeated or be one of 3,000 commonly used long passwords, and there are no other composition rules.
- **Failed logins are slowed down.** After 10 failures in a minute from one address the server answers 429 for the rest of that minute, and after 5 wrong passwords in a row for a username each further try has to wait twice as long as the last, up to 15 minutes. A wrong password never locks anything for good, and the command line always gets you back in. A wrong username and a wrong password get the exact same answer and take the same time, so the login can't be used to find out which usernames exist.
- **Every request needs a login, not just the API.** Anything other than the health check, setup and the login itself is refused without a valid session or token, unknown addresses included, and the API description at `/api/openapi.json` now needs one too. Pages also send `X-Frame-Options: DENY` and `Cross-Origin-Resource-Policy: same-origin`. Session cookies are HttpOnly and SameSite=Strict. The server log records sign-ins, sign-outs, password changes and token changes without ever writing a password, token, code or a username that has no account.

- **The database file is made readable by its owner only**, along with its `-wal` and `-shm` files, because it now holds the nhentai API key. This happens every time the app opens it, from the command line or the server, on Linux and macOS (Windows has no such file modes); if it can't change them, the log says so. Anything else that reads the database as another user, such as a backup job or a container running under a different user, loses access, so run it as the same user.
- **The server refuses writes that a browser sends from another website, and it only answers to `127.0.0.1`, `localhost` and `[::1]`, plus any names you add to `ALLOWED_HOSTS`.** The one exception is `HOST` beyond this computer with neither `ALLOWED_HOSTS` nor `TRUSTED_PROXIES` set, where any name is answered. That stops a web page you visit from reaching the server through your own browser.

## [0.1.1] - 2026-12-26

### Changed

- **Split folders and gallery folders in the library can be symlinks**, for example to put some ranges on another disk. Each cbz is now built in the folder it ends up in, so the final move never crosses disks. Files inside them are still never written through a link: a page or temporary file that is a symlink stops that gallery with an error, and a cbz that is a symlink to a real file counts as already downloaded.

### Fixed

- **A gallery whose page data is out of date now stops at the first missing page** instead of asking the image servers for every page, which nhentai treats as abuse and answers with a ban. Pages already downloaded are kept; fetch the gallery's metadata again and rerun it.

## [0.1.0] - 2026-12-24

### Added

- **Downloads and the cbz library.** `python -m app.cli download` with `--ids`, `--downloadme` or `--tags` downloads each gallery's pages and builds the same `{id} {title}.cbz` with `ComicInfo.xml` the Rust version made, in the same `LIBRARY_SPLIT` folders, so new files sit next to an existing library.
- **A gallery already in the library is never downloaded twice.** Any `{id} *.cbz` in its folder counts, even if the title on nhentai or the naming rules have changed since.

- **nhentai API key support.** Set `NHENTAI_API_KEY` to use your own key and the higher limits that come with it. If nhentai asks for a key or refuses one, the run stops with a message saying so, and a request blocked by nhentai's protection is reported as a block, not as a key problem.

### Changed

- **`ComicInfo.xml` leaves out `Translator` when there is no scanlator**, instead of sometimes writing an empty element.
- **New cbz files use the system's default permissions** instead of being readable and writable by every user. If a reader such as Komga runs as a different user and can no longer open new files, give it access through a shared group or set the umask of the account that runs the app.
- **`DOWNLOAD_WORKERS` must be between 1 and 16.** Any other value stops the run with a message naming the setting.
- **Each page gets 3 tries across the image servers instead of every server over 5 rounds.** A gallery with a broken page now fails in seconds instead of minutes, and a page the servers answer with 404 fails at once. When an image server says it is overloaded or rate limited, every download waits out that pause together instead of each worker hammering it. If a gallery fails, run it again; pages already downloaded are kept.
- **`LIBRARY_PATH` always means the folder itself, with or without a trailing slash.** The old version glued the file name onto the setting, so `LIBRARY_PATH=/library` put files like `/library300000 title.cbz` next to the folder instead of in it. If you had that, move those files into the folder before you run a download, or they get downloaded again. A warning names them when it finds any.
- **Ctrl+C stops a download right away** with exit code 130. Pages that were still queued are dropped and the ones already downloading finish.

- **Rewritten in Python.** The metadata side now runs as `python -m app.cli metadata` with `--ids`, `--downloadme` or `--tags`, and fills the same database the Rust version used. An existing `db.sqlite` is adopted with only one small bookkeeping table added, and the Rust version can still open a database this one has written. A database whose schema does not match the Rust version exactly is refused, and the database file is left untouched.
- **Stricter with bad data from nhentai.** A gallery with a missing or malformed field is skipped with a clear message instead of being saved with guessed values.
- **Clear errors instead of silent ones.** Rate limits back off for a short, fixed time and then stop with a message. A run exits with an error when any gallery failed, the run had to stop early or a search was cut off; galleries nhentai no longer has are reported but are not failures.
- **No config file needed.** Without `./config/.env` the app now runs on the defaults instead of writing a default file and stopping.
- **Logs go to the console only.** The app writes no dated log files under `./log/`.
- **The blacklist is on by default.** If your config leaves out `DONTDOWNLOADME_FILEPATH`, the app now reads `./config/dontdownloadme.txt` when that file exists. The Rust version skipped the blacklist entirely in that case, so if you kept ids in that file without meaning them to apply, empty it or point the key somewhere else.
- **Config problems stop with a message.** A `config/.env` that is not UTF-8 (for example saved by Notepad as ANSI), a folder in its place, a file that cannot be read or a path setting that cannot be resolved ends the run with a line naming the problem instead of a crash.

### Fixed

- **No more empty or half-downloaded pages.** A new page is checked for its full size and a real image header before it is used. A page left by an earlier run is reused only if it has a real image header and a complete ending; otherwise it is downloaded again. A gallery with a missing page fails without writing a cbz.
- **`CIRCUMVENT_LOAD_BALANCER` works.** It used to fail every page with "status code 200 OK".
- **A finished cbz is never overwritten**, and only the files the app wrote are cleaned up afterwards.

- **`downloadme.txt` and `dontdownloadme.txt` saved by Windows Notepad.** A file saved as UTF-8 with a BOM no longer loses its first id, so the first gallery in a blacklist is respected.

### Removed

- **The Rust app, the old Dockerfile and docker-compose file.** They are kept under the `rust-reference` tag. Docker comes back in a later release.
- **The `USER_AGENT`, `COOKIE`, `CF_CLEARANCE` and `CSRFTOKEN` settings.** The new API does not need them; old config files that still set them keep working and get a one-line notice.

### Security

- **The nhentai API key is only ever sent to the nhentai API**, never to the image servers.
