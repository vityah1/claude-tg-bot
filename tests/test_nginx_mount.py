"""deploy/nginx/vhworx-mount.conf in a real nginx (docker): `nginx -t` passes, every address routes.

Skipped where docker is missing. The shared include of server-config is stubbed with one header.
"""

import shutil
import subprocess
import time
import urllib.error
import urllib.request
import uuid

import pytest

from site_build import build

IMAGE = "nginx:alpine"
SERVER_BLOCK = """
server {
    listen 80;
    server_name vhworx.com;
    absolute_redirect off;
    include /etc/nginx/vhworx-mounts/*.conf;
    location / { return 418; }
}
"""


def _docker_ok() -> bool:
    if not shutil.which("docker"):
        return False
    return subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0


pytestmark = pytest.mark.skipif(not _docker_ok(), reason="docker is not available")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@pytest.fixture(scope="module")
def nginx(tmp_path_factory):
    d = tmp_path_factory.mktemp("nginx")
    d.chmod(0o755)
    site = d / "sites" / "claude-tg-bot"
    site.mkdir(parents=True)
    build.write(build.build_files(), site / "releases" / "r1")
    (site / "current").symlink_to("releases/r1")
    (d / "shared").mkdir()
    (d / "shared" / "security_headers.conf").write_text(
        'add_header X-Content-Type-Options "nosniff" always;\n'
    )
    (d / "mounts").mkdir()
    shutil.copy(build.NGINX_MOUNT, d / "mounts" / "claude-tg-bot.conf")
    (d / "default.conf").write_text(SERVER_BLOCK)
    for p in d.rglob("*"):
        p.chmod(0o755 if p.is_dir() else 0o644)
    name = f"ccbot-site-test-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        [
            "docker", "run", "-d", "--name", name, "-p", "127.0.0.1::80",
            "-v", f"{d / 'default.conf'}:/etc/nginx/conf.d/default.conf:ro",
            "-v", f"{d / 'shared'}:/etc/nginx/shared:ro",
            "-v", f"{d / 'mounts'}:/etc/nginx/vhworx-mounts:ro",
            "-v", f"{d / 'sites'}:/var/www/sites:ro",
            IMAGE,
        ],
        check=True,
        capture_output=True,
        timeout=300,
    )  # fmt: skip
    try:
        port = (
            subprocess.run(
                ["docker", "port", name, "80/tcp"], check=True, capture_output=True, text=True
            )
            .stdout.split(":")[-1]
            .strip()
        )
        base = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                urllib.request.urlopen(base + "/claude-tg-bot", timeout=1)
                break
            except (urllib.error.URLError, ConnectionError):
                time.sleep(0.1)
        yield name, base
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def get(base: str, path: str) -> tuple[int, str, str]:
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(base + path, timeout=5) as r:
            return r.status, r.headers.get("Content-Type", ""), r.headers.get("Location", "")
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", ""), e.headers.get("Location", "")


def test_config_test_passes(nginx):
    name, _ = nginx
    res = subprocess.run(["docker", "exec", name, "nginx", "-t"], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


@pytest.mark.parametrize("code", [c for c, _ in build.languages()])
def test_every_language_page_is_served(nginx, code):
    _, base = nginx
    status, ctype, _ = get(base, build.page_path(code))
    assert status == 200 and ctype.startswith("text/html")


@pytest.mark.parametrize(
    ("path", "status", "ctype", "location"),
    [
        ("/claude-tg-bot/whats-new", 200, "text/html", ""),
        ("/uk/claude-tg-bot/whats-new", 200, "text/html", ""),
        ("/claude-tg-bot/news.json", 200, "application/json", ""),
        ("/claude-tg-bot/product.json", 200, "application/json", ""),
        ("/claude-tg-bot/news.rss", 200, "application/rss+xml", ""),
        ("/uk/claude-tg-bot/news.rss", 200, "application/rss+xml", ""),
        ("/sitemap-claude-tg-bot.xml", 200, "", ""),
        ("/claude-tg-bot/", 301, "", "/claude-tg-bot"),
        ("/ru/claude-tg-bot/", 301, "", "/ru/claude-tg-bot"),
        ("/en/claude-tg-bot", 301, "", "/claude-tg-bot"),
        ("/en/claude-tg-bot/whats-new", 301, "", "/claude-tg-bot/whats-new"),
        ("/ru/claude-tg-bot/whats-new", 404, "", ""),  # the news page exists in en/uk only
        # Languages the page no longer has.
        ("/de/claude-tg-bot", 301, "", "/claude-tg-bot"),
        ("/ar/claude-tg-bot/", 301, "", "/claude-tg-bot"),
        # Not ours: left to the hub.
        ("/claude-tg-botx", 418, "", ""),
        ("/xx/claude-tg-bot", 418, "", ""),
        ("/nginx/vhworx-mount.conf", 418, "", ""),
    ],
)
def test_addresses(nginx, path, status, ctype, location):
    _, base = nginx
    got_status, got_ctype, got_location = get(base, path)
    assert got_status == status
    assert got_ctype.startswith(ctype)
    assert got_location == location


def test_security_headers_reach_every_kind_of_file(nginx):
    _, base = nginx
    for path in (
        "/claude-tg-bot",
        "/ru/claude-tg-bot",
        "/claude-tg-bot/news.rss",
        "/sitemap-claude-tg-bot.xml",
    ):
        with urllib.request.urlopen(base + path, timeout=5) as r:
            assert r.headers.get("X-Content-Type-Options") == "nosniff", path
