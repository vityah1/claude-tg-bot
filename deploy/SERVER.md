# Product page deploy: one-time server setup

The page `vhworx.com/claude-tg-bot` (every language) is built from this repo by
`.github/workflows/site.yml` on a GitHub-hosted runner (the repo is public: never a
self-hosted runner) and shipped over SSH as one tarball to `deploy/receive.sh`, the
forced command of a dedicated deploy key. The script checks the archive, unpacks it into
`/var/www/sites/claude-tg-bot/releases/<time>`, installs this repo's nginx rules
(`deploy/nginx/vhworx-mount.conf`) through `nginx-apply` when they changed, switches
`current`, keeps 10 releases and leaves a note for the hub in `/var/spool/vhworx-hub/`.

Everything below runs once, as root, on 161.97.138.40. Nothing here is run by the workflow.

## Prerequisites from other repos

- **server-config**: `/usr/local/bin/nginx-apply <new file> <target>` (atomic install,
  `nginx -t`, reload, restore the old file on failure, non-zero exit), and
  `/etc/nginx/shared/security_headers.conf`. 🔴 `nginx-apply` must accept exactly two
  arguments and only targets under `/etc/nginx/vhworx-mounts/`: the sudoers line below
  passes a wildcard. It should also refuse a mount file whose locations leave the product's
  own addresses or whose `root` is outside `/var/www/sites/<product>/current` — whoever can
  push to `master` (or holds the deploy key) writes nginx rules for vhworx.com.
- **vhworx-hub** (or, until it exists, the current vhworx.com server block): the server
  block for vhworx.com has `include /etc/nginx/vhworx-mounts/*.conf;` **before** its own
  regex locations, and the directory exists (`install -d -m 755 /etc/nginx/vhworx-mounts`).
  The hub's sitemap index lists `https://vhworx.com/sitemap-claude-tg-bot.xml`, and its
  spool directory exists: `install -d -o root -g vhworx-hub -m 2770 /var/spool/vhworx-hub`.

## 1. The user

```bash
groupadd --system vhworx-hub 2>/dev/null || true
useradd --system --create-home --home-dir /var/lib/ccbot-site \
        --shell /bin/sh --groups vhworx-hub ccbot-site
passwd -l ccbot-site
```

The login shell is `/bin/sh`, not `nologin`: sshd runs even a forced command through the
user's shell, so `nologin` would refuse every deploy. The account still has no shell for
anyone: no password, and its only key is `restrict`ed to the forced command (step 3).

## 2. The receiver and the site directory

```bash
install -d -o root -g root -m 755 /usr/local/lib/ccbot-site
install -o root -g root -m 755 deploy/receive.sh /usr/local/lib/ccbot-site/receive.sh
install -d -o ccbot-site -g ccbot-site -m 755 /var/www/sites/claude-tg-bot
```

The receiver belongs to root, so a deploy cannot change its own checks. 🔴 When
`deploy/receive.sh` changes in the repo, copy it again with the `install` line above.

## 3. The deploy key

On any machine (the private key never stays anywhere but the GitHub secret):

```bash
ssh-keygen -t ed25519 -N '' -C 'github-actions claude-tg-bot site' -f ccbot-site-deploy
```

On the server, the key file belongs to root, so the user cannot edit its own forced command:

```bash
install -d -o root -g root -m 755 /var/lib/ccbot-site/.ssh
cat > /var/lib/ccbot-site/.ssh/authorized_keys <<'EOF'
restrict,command="/usr/local/lib/ccbot-site/receive.sh" ssh-ed25519 AAAA...(ccbot-site-deploy.pub) github-actions claude-tg-bot site
EOF
chown root:root /var/lib/ccbot-site/.ssh/authorized_keys
chmod 644 /var/lib/ccbot-site/.ssh/authorized_keys
```

If sshd has `AllowUsers` / `AllowGroups`, add `ccbot-site` there and `systemctl reload ssh`.

## 4. sudo: nginx-apply and nothing else

```bash
cat > /etc/sudoers.d/ccbot-site <<'EOF'
ccbot-site ALL=(root) NOPASSWD: /usr/local/bin/nginx-apply /var/www/sites/claude-tg-bot/releases/*/nginx/vhworx-mount.conf /etc/nginx/vhworx-mounts/claude-tg-bot.conf
EOF
chmod 440 /etc/sudoers.d/ccbot-site
visudo -cf /etc/sudoers.d/ccbot-site
```

## 5. GitHub secrets

```bash
gh secret set SITE_DEPLOY_KEY -R vityah1/claude-tg-bot < ccbot-site-deploy
ssh-keyscan -4 -t ed25519 161.97.138.40 > known_hosts.line
# compare with: ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub (on the server)
ssh-keygen -lf known_hosts.line
gh secret set SITE_KNOWN_HOSTS -R vityah1/claude-tg-bot < known_hosts.line
shred -u ccbot-site-deploy
```

- `SITE_DEPLOY_KEY` — the private key of step 3.
- `SITE_KNOWN_HOSTS` — the server's pinned ed25519 host key line (`StrictHostKeyChecking=yes`).

## 6. First deploy and check

Run the workflow by hand (`gh workflow run site.yml -R vityah1/claude-tg-bot`), then:

```bash
readlink /var/www/sites/claude-tg-bot/current
journalctl -t claude-tg-bot-deploy -n 20
curl -sI https://vhworx.com/claude-tg-bot https://vhworx.com/de/claude-tg-bot \
          https://vhworx.com/claude-tg-bot/product.json https://vhworx.com/sitemap-claude-tg-bot.xml
```

Until the mount is included, vhworx.com/claude-tg-bot is still FinMan's page; once it is,
these rules win for the product's addresses and FinMan's route (`api/vhworx/route.py`,
page `ccbot`, template `claude-tg-bot.html`, texts `FRONT_VHWORX_CCBOT_*`) can be removed.

## Rollback

Point `current` at an earlier release (as `ccbot-site`):
`ln -sfn releases/<older> /var/www/sites/claude-tg-bot/.current.new && mv -Tf /var/www/sites/claude-tg-bot/.current.new /var/www/sites/claude-tg-bot/current`.
The nginx rules of that release: `sudo /usr/local/bin/nginx-apply /var/www/sites/claude-tg-bot/releases/<older>/nginx/vhworx-mount.conf /etc/nginx/vhworx-mounts/claude-tg-bot.conf`.
