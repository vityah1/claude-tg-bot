"""deploy/receive.sh on a temporary site root: a good build goes live, anything else is refused."""

import io
import json
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from site_build import build

ROOT = Path(__file__).resolve().parents[1]
RECEIVE = ROOT / "deploy" / "receive.sh"
SHA = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture(scope="module")
def site(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("build") / "out"
    build.write(build.build_files(), out)
    return out


def pack(site: Path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.add(site, arcname=".")
    return buf.getvalue()


def pack_with(site: Path, extra: tarfile.TarInfo, data: bytes = b"x") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.add(site, arcname=".")
        if extra.isfile():
            extra.size = len(data)
            tar.addfile(extra, io.BytesIO(data))
        else:
            tar.addfile(extra)
    return buf.getvalue()


@pytest.fixture
def server(tmp_path) -> dict:
    root = tmp_path / "sites" / "claude-tg-bot"
    root.mkdir(parents=True)
    spool = tmp_path / "spool"
    spool.mkdir()
    calls = tmp_path / "apply-calls"
    apply = tmp_path / "nginx-apply"
    # Stands in for server-config's tool: records the call, installs the file, fails on demand.
    apply.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "$1 $2" >> "{calls}"\n'
        '[ -n "${APPLY_FAIL:-}" ] && exit 3\n'
        'cp "$1" "$2"\n'
    )
    apply.chmod(0o755)
    return {
        "root": root,
        "spool": spool,
        "calls": calls,
        "target": tmp_path / "mounts" / "claude-tg-bot.conf",
        "env": {
            "PATH": os.environ["PATH"],
            "SITE_ROOT": str(root),
            "SPOOL_DIR": str(spool),
            "NGINX_APPLY": str(apply),
            "NGINX_TARGET": str(tmp_path / "mounts" / "claude-tg-bot.conf"),
            "SYSLOG": "0",
            "SSH_ORIGINAL_COMMAND": f"deploy {SHA}",
        },
    }


def run(server: dict, data: bytes, **env: str) -> subprocess.CompletedProcess:
    (server["target"]).parent.mkdir(exist_ok=True)
    return subprocess.run(
        ["bash", str(RECEIVE)],
        input=data,
        env={**server["env"], **env},
        capture_output=True,
        timeout=60,
    )


def releases(server: dict) -> list[str]:
    return sorted(p.name for p in (server["root"] / "releases").iterdir())


def apply_calls(server: dict) -> int:
    return len(server["calls"].read_text().splitlines()) if server["calls"].exists() else 0


def test_a_good_build_goes_live(server, site):
    res = run(server, pack(site))
    assert res.returncode == 0, res.stderr.decode()
    current = server["root"] / "current"
    assert current.is_symlink()
    assert (current / "claude-tg-bot" / "index.html").read_bytes() == (
        site / "claude-tg-bot" / "index.html"
    ).read_bytes()
    assert (current / "uk" / "claude-tg-bot" / "index.html").exists()
    # The nginx rules were new, so they were applied and installed.
    assert apply_calls(server) == 1
    assert server["target"].read_bytes() == (site / "nginx" / "vhworx-mount.conf").read_bytes()
    (note,) = list(server["spool"].iterdir())
    body = json.loads(note.read_text())
    assert body["product"] == "claude-tg-bot" and body["sha"] == SHA and body["at"].endswith("Z")
    assert not list(server["root"].glob(".incoming.*"))


def test_unchanged_nginx_rules_are_not_applied_again(server, site):
    assert run(server, pack(site)).returncode == 0
    assert run(server, pack(site)).returncode == 0
    assert apply_calls(server) == 1
    assert len(releases(server)) == 2


def test_old_releases_are_pruned(server, site):
    for _ in range(4):
        assert run(server, pack(site), KEEP="2").returncode == 0
    kept = releases(server)
    assert len(kept) == 2
    assert os.readlink(server["root"] / "current") == f"releases/{kept[-1]}"


def test_no_spool_directory_is_not_an_error(server, site):
    server["spool"].rmdir()
    assert run(server, pack(site)).returncode == 0


def test_refused_nginx_rules_keep_the_live_site(server, site):
    assert run(server, pack(site)).returncode == 0
    before = os.readlink(server["root"] / "current")
    server["target"].write_text("# older rules\n")  # make the new rules "changed"
    res = run(server, pack(site), APPLY_FAIL="1")
    assert res.returncode != 0 and b"nginx-apply refused" in res.stderr
    assert os.readlink(server["root"] / "current") == before
    assert len(releases(server)) == 1  # the refused release is gone


def _bad(server: dict, data: bytes, why: bytes) -> None:
    res = run(server, data)
    assert res.returncode != 0
    assert why in res.stderr, res.stderr.decode()
    assert not (server["root"] / "current").exists()
    assert releases(server) == []


def test_refuses_path_traversal(server, site):
    _bad(
        server,
        pack_with(site, tarfile.TarInfo("claude-tg-bot/../../evil.html")),
        b"leaves the release",
    )


def test_refuses_absolute_paths(server, site):
    _bad(server, pack_with(site, tarfile.TarInfo("/etc/evil")), b"absolute path")


def test_refuses_links(server, site):
    link = tarfile.TarInfo("claude-tg-bot/passwd")
    link.type = tarfile.SYMTYPE
    link.linkname = "/etc/passwd"
    _bad(server, pack_with(site, link), b"not a plain file or directory")


def test_refuses_unexpected_names(server, site):
    _bad(server, pack_with(site, tarfile.TarInfo("index.html")), b"unexpected top-level name")
    _bad(
        server,
        pack_with(site, tarfile.TarInfo("en/claude-tg-bot/index.html")),
        b"unexpected top-level name",
    )
    _bad(server, pack_with(site, tarfile.TarInfo("de/other/index.html")), b"unexpected 'de/other")
    _bad(
        server,
        pack_with(site, tarfile.TarInfo("nginx/other.conf")),
        b"unexpected 'nginx/other.conf'",
    )


def test_refuses_oversize_upload(server, site):
    data = pack(site)
    res = run(server, data, MAX_BYTES=str(len(data) - 1))
    assert res.returncode != 0 and b"larger than" in res.stderr
    assert releases(server) == []


def test_refuses_oversize_unpacked(server, site):
    res = run(server, pack(site), MAX_UNPACKED="1000")
    assert res.returncode != 0 and b"unpacked size" in res.stderr


def test_refuses_garbage_and_empty(server):
    _bad(server, b"not a tarball", b"not a gzip tar archive")
    _bad(server, b"", b"empty upload")


def test_refuses_an_archive_without_the_page(server, tmp_path):
    other = tmp_path / "other"
    (other / "claude-tg-bot").mkdir(parents=True)
    (other / "claude-tg-bot" / "news.json").write_text("{}")
    _bad(server, pack(other), b"index.html is missing")


@pytest.mark.parametrize("cmd", ["", "deploy", "deploy xyz", f"deploy {SHA}; rm -rf /", "bash"])
def test_refuses_any_other_command(server, site, cmd):
    res = run(server, pack(site), SSH_ORIGINAL_COMMAND=cmd)
    assert res.returncode != 0 and b"unexpected command" in res.stderr
