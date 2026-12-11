# gnome-grok-build-usage

**Grok Build** usage and credit on the **GNOME** top bar: icon, `$ used / limit`, percentage, and a menu with plan details. Uses your logged-in Grok Build desktop session and the same data as the [usage dashboard](https://grok.com/dashboard/usage).

Unofficial tool — not affiliated with Grok Build.

![Grok Build usage on the GNOME top panel](assets/screenshot.png)

## How it works

A **Python daemon** (autostart) reads your session, calls the usage API, and writes a cache file. The **GNOME extension** only reads that file and draws the panel — Shell does not call the API on its own.

```text
  state.vscdb ──► daemon ──► grok.com
                    │
                    ▼
               status.json  ◄── extension (top bar)
```

The daemon refreshes the cache every **5 minutes** by default; the extension re-reads it every **30 seconds**. **Refresh now** in the menu runs an immediate fetch and updates the bar as soon as it finishes.

`gnome-grok-usage --daemon` detaches from the terminal (a second start reports the existing pid). Output goes to `~/.cache/gnome-grok-usage/daemon.log`. Closing the terminal does not stop it. Login autostart launches the same command.

### Panel bar colors

The progress bar uses the same **included usage %** shown in the panel (`$ used / limit` and the number beside it — from the dashboard “included” bucket, not a separate token counter):

| Usage | Bar | Label text |
|-------|-----|------------|
| **Below 80%** | Neutral gray | Light |
| **80%–94%** | Yellow (warning) | Dark (readability on yellow) |
| **95% and above** | Burgundy (critical) | Light |

The amount and percentage in the bar are **bold** so they stand out as usage climbs.

**Requirements:** GNOME Shell 45+, Grok Build logged in, Python 3.10+ (stdlib only).

## Session token

On current Grok Build builds the token stored in `state.vscdb` is an
**encrypted `v11` blob** (`grok-safe-storage:v1:…`), not a JWT. The daemon
decrypts it with the same secret the app already keeps in the login keyring.
That item is still labeled **grok Safe Storage**. On Linux it asks the Secret Service
(`chrome_libsecret_os_crypt_password_v2`, application `grok`) via
`secret-tool` or, if that is not installed, `python3-secretstorage`, then
AES-128-CBC. Nothing is written to disk, and you do not paste a cookie.

The GNOME keyring must be unlocked (it normally is after you log in).
`gnome-grok-usage` runs with `/usr/bin/python3`, which already has
`python3-secretstorage` on Ubuntu. Check with:

```bash
gnome-grok-usage --check
```

If the keyring is locked or the blob format changes,
save the browser cookie once:

```bash
gnome-grok-usage --set-token    # prompts without echo, saves with mode 600
```

To get the value: open [grok.com/dashboard/usage](https://grok.com/dashboard/usage)
→ DevTools (F12) → **Application** → **Cookies** → `https://grok.com` → copy
`WorkosgrokSessionToken`.

That fallback is read from `~/.config/gnome-grok-usage/token`
(override with `grok_USAGE_TOKEN_FILE`) only when the encrypted session
in `state.vscdb` cannot be opened.
A file is used instead of `grok_SESSION_TOKEN` because **GNOME autostart does
not inherit your login shell environment** — an `export` in `~/.profile` never
reaches the daemon.

> Re-run `--set-token` when a manually saved cookie expires and the panel shows
> `—`. It is a credential in plain text on disk with mode `600`. The automatic
> path does not write the session token.

## Install

```bash
cd /path/to/gnome-grok-usage
chmod +x install.sh bin/gnome-grok-usage
./install.sh
```

`install.sh` installs the **Grok Build** extension (`gnome-grok-usage@local`), enables daemon autostart, and records the repo path for the extension. If the bar does not appear, reload GNOME Shell: **Alt+F2** → `r`.

## Uninstall

```bash
gnome-extensions disable gnome-grok-usage@local
rm -rf ~/.local/share/gnome-shell/extensions/gnome-grok-usage@local
rm -f ~/.config/autostart/gnome-grok-usage-daemon.desktop
pkill -f 'gnome-grok-usage --daemon' || true
```

Reload Shell: **Alt+F2** → `r`. Optional cleanup: `~/.config/gnome-grok-usage` and `~/.cache/gnome-grok-usage`.
