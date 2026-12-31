"""Unit tests for boxxkite.backup archive create/inspect/restore."""

from __future__ import annotations

import gzip
import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from boxxkite.backup import BackupError, KeyMaterialRef, create_backup, inspect_backup, restore_backup


def _write_tree(root: Path, files: dict[str, str]) -> Path:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def test_create_inspect_restore_roundtrip_volumes(tmp_path: Path):
    vol_a = _write_tree(tmp_path / "src-a", {"hello.txt": "hello", "nested/x.txt": "x"})
    vol_b = _write_tree(tmp_path / "src-b", {"only.txt": "b"})
    archive = tmp_path / "backup.tar.gz"

    created = create_backup(
        archive,
        volume_paths={"uploads": vol_a, "workspace": vol_b},
        key_material=KeyMaterialRef(
            secrets_kms_backend="local",
            encryption_key_id=None,
        ),
    )
    assert created == archive
    assert archive.is_file()

    manifest = inspect_backup(archive)
    assert manifest.schema_version == 1
    assert manifest.has_postgres is False
    assert manifest.volumes == ["uploads", "workspace"]
    assert "key-material.json" in manifest.members
    assert "volumes/uploads.tar.gz" in manifest.members

    dest_a = tmp_path / "dest-a"
    dest_b = tmp_path / "dest-b"
    restore_backup(
        archive,
        volume_paths={"uploads": dest_a, "workspace": dest_b},
    )
    assert (dest_a / "hello.txt").read_text(encoding="utf-8") == "hello"
    assert (dest_a / "nested" / "x.txt").read_text(encoding="utf-8") == "x"
    assert (dest_b / "only.txt").read_text(encoding="utf-8") == "b"


def test_create_with_postgres_dump_file(tmp_path: Path):
    dump = tmp_path / "dump.sql"
    dump.write_text("SELECT 1;\n", encoding="utf-8")
    archive = tmp_path / "pg.tar.gz"

    create_backup(
        archive,
        postgres_dump=dump,
        key_material=KeyMaterialRef(secrets_kms_backend="aws", encryption_key_id="arn:aws:kms:test"),
    )
    manifest = inspect_backup(archive)
    assert manifest.has_postgres is True
    assert manifest.key_material["encryption_key_id"] == "arn:aws:kms:test"

    with tarfile.open(archive, "r:gz") as handle:
        key = handle.extractfile("key-material.json")
        assert key is not None
        payload = json.loads(key.read().decode("utf-8"))
    assert "SECRETS_LOCAL_DEV_KMS_KEY" in payload["note"]
    assert "raw" not in json.dumps(payload).lower() or "never" in payload["note"].lower()


def test_restore_postgres_requires_confirm_flag(tmp_path: Path):
    dump = tmp_path / "dump.sql.gz"
    with gzip.open(dump, "wb") as gz:
        gz.write(b"SELECT 1;\n")
    archive = tmp_path / "pg.tar.gz"
    create_backup(archive, postgres_dump=dump)

    with pytest.raises(BackupError, match="confirm-key-available"):
        restore_backup(archive, database_url="postgresql://localhost/boxxkite")


def test_create_requires_something_to_back_up(tmp_path: Path):
    with pytest.raises(BackupError, match="Nothing to back up"):
        create_backup(tmp_path / "empty.tar.gz")


def test_create_rejects_non_targz_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    vol = _write_tree(tmp_path / "vol", {"a.txt": "a"})
    with pytest.raises(BackupError, match=".tar.gz"):
        create_backup(tmp_path / "backup.zip", volume_paths={"v": vol})


def test_create_refuses_overwrite(tmp_path: Path):
    vol = _write_tree(tmp_path / "vol", {"a.txt": "a"})
    archive = tmp_path / "backup.tar.gz"
    create_backup(archive, volume_paths={"v": vol})
    with pytest.raises(BackupError, match="overwrite"):
        create_backup(archive, volume_paths={"v": vol})


def test_checksum_mismatch_detected(tmp_path: Path):
    vol = _write_tree(tmp_path / "vol", {"a.txt": "a"})
    archive = tmp_path / "backup.tar.gz"
    create_backup(archive, volume_paths={"uploads": vol})

    # Tamper with a member inside the archive.
    staging = tmp_path / "evil"
    staging.mkdir()
    with tarfile.open(archive, "r:gz") as handle:
        try:
            handle.extractall(staging, filter="data")
        except TypeError:
            handle.extractall(staging)
    member = staging / "volumes" / "uploads.tar.gz"
    member.write_bytes(member.read_bytes() + b"tamper")
    evil = tmp_path / "evil.tar.gz"
    with tarfile.open(evil, "w:gz") as handle:
        for path in sorted(staging.rglob("*")):
            if path.is_file():
                handle.add(path, arcname=str(path.relative_to(staging)))

    with pytest.raises(BackupError, match="Checksum mismatch"):
        inspect_backup(evil)


def test_rejects_path_traversal_in_manifest_member_digests(tmp_path: Path):
    from boxxkite.backup.archive import BackupManifest, _sha256_file, _verify_member_digests

    root = tmp_path / "extracted"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("not an archive member", encoding="utf-8")
    manifest = BackupManifest(
        schema_version=1,
        created_at_utc="2026-01-01T00-00-00Z",
        members={"../outside.txt": _sha256_file(outside)},
    )

    with pytest.raises(BackupError, match="unsafe archive member path"):
        _verify_member_digests(root, manifest)


def test_rejects_path_traversal_in_volume_tarball(tmp_path: Path):
    # Build a hand-crafted archive with a traversal member under volumes/.
    staging = tmp_path / "staging"
    (staging / "volumes").mkdir(parents=True)
    bad_vol = staging / "volumes" / "uploads.tar.gz"
    with tarfile.open(bad_vol, "w:gz") as handle:
        info = tarfile.TarInfo(name="../escape.txt")
        data = b"nope"
        info.size = len(data)
        import io

        handle.addfile(info, io.BytesIO(data))

    key = {
        "secrets_kms_backend": None,
        "encryption_key_id": None,
        "local_dev_key_env": "SECRETS_LOCAL_DEV_KMS_KEY",
        "note": "test",
    }
    (staging / "key-material.json").write_text(json.dumps(key), encoding="utf-8")
    from boxxkite.backup.archive import _sha256_file

    members = {
        "key-material.json": _sha256_file(staging / "key-material.json"),
        "volumes/uploads.tar.gz": _sha256_file(bad_vol),
    }
    manifest = {
        "schema_version": 1,
        "created_at_utc": "2026-01-01T00-00-00Z",
        "members": members,
        "volumes": ["uploads"],
        "has_postgres": False,
        "key_material": key,
    }
    (staging / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    archive = tmp_path / "bad.tar.gz"
    with tarfile.open(archive, "w:gz") as handle:
        for path in sorted(staging.rglob("*")):
            if path.is_file():
                handle.add(path, arcname=str(path.relative_to(staging)))

    dest = tmp_path / "out"
    dest.mkdir()
    with pytest.raises(BackupError, match="unsafe archive member"):
        restore_backup(archive, volume_paths={"uploads": dest})


def test_rejects_symlink_member_in_volume_tarball(tmp_path: Path):
    """Regression for the 3.11 extract fallback: reject symlink members."""
    staging = tmp_path / "staging"
    (staging / "volumes").mkdir(parents=True)
    bad_vol = staging / "volumes" / "uploads.tar.gz"
    with tarfile.open(bad_vol, "w:gz") as handle:
        info = tarfile.TarInfo(name="evil-link")
        info.type = tarfile.SYMTYPE
        info.linkname = "../outside-secret"
        handle.addfile(info)

    key = {
        "secrets_kms_backend": None,
        "encryption_key_id": None,
        "local_dev_key_env": "SECRETS_LOCAL_DEV_KMS_KEY",
        "note": "test",
    }
    (staging / "key-material.json").write_text(json.dumps(key), encoding="utf-8")
    from boxxkite.backup.archive import _sha256_file

    members = {
        "key-material.json": _sha256_file(staging / "key-material.json"),
        "volumes/uploads.tar.gz": _sha256_file(bad_vol),
    }
    manifest = {
        "schema_version": 1,
        "created_at_utc": "2026-01-01T00-00-00Z",
        "members": members,
        "volumes": ["uploads"],
        "has_postgres": False,
        "key_material": key,
    }
    (staging / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    archive = tmp_path / "bad-symlink.tar.gz"
    with tarfile.open(archive, "w:gz") as handle:
        for path in sorted(staging.rglob("*")):
            if path.is_file():
                handle.add(path, arcname=str(path.relative_to(staging)))

    dest = tmp_path / "out"
    dest.mkdir()
    with pytest.raises(BackupError, match="Refusing link archive member"):
        restore_backup(archive, volume_paths={"uploads": dest})


def test_run_pg_dump_hides_password_and_streams(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from boxxkite.backup import archive as archive_mod

    captured: dict = {}

    class FakeStdout:
        def __init__(self, chunks: list[bytes]):
            self._chunks = list(chunks)

        def read(self, _size: int = -1) -> bytes:
            if not self._chunks:
                return b""
            return self._chunks.pop(0)

    class FakeProc:
        def __init__(self, cmd, env, **_kwargs):
            captured["cmd"] = list(cmd)
            captured["env_password"] = env.get("PGPASSWORD")
            self.stdout = FakeStdout([b"SELECT ", b"1;\n"])
            self.stderr = FakeStdout([])

        def wait(self) -> int:
            return 0

    monkeypatch.setattr(archive_mod.shutil, "which", lambda _bin: "/usr/bin/pg_dump")
    monkeypatch.setattr(archive_mod.subprocess, "Popen", FakeProc)

    dest = tmp_path / "out.sql.gz"
    archive_mod._run_pg_dump(
        "postgresql://alice:super-secret@localhost:5432/boxxkite",
        dest,
        pg_dump_bin="pg_dump",
    )

    assert captured["env_password"] == "super-secret"
    assert "super-secret" not in " ".join(captured["cmd"])
    with gzip.open(dest, "rb") as gz:
        assert gz.read() == b"SELECT 1;\n"


def test_create_refuses_symlink_that_restore_would_reject(tmp_path: Path):
    vol = _write_tree(tmp_path / "src", {"real.txt": "x"})
    try:
        (vol / "link.txt").symlink_to("real.txt")
    except OSError:
        pytest.skip("creating symlinks is not permitted on this machine")
    archive = tmp_path / "backup.tar.gz"
    with pytest.raises(BackupError, match="symlink"):
        create_backup(archive, volume_paths={"uploads": vol})
    assert not archive.exists()


def test_hardlinked_files_roundtrip(tmp_path: Path):
    vol = _write_tree(tmp_path / "src", {"a.txt": "same"})
    (vol / "b.txt").hardlink_to(vol / "a.txt")
    archive = create_backup(tmp_path / "backup.tar.gz", volume_paths={"uploads": vol})

    dest = tmp_path / "dest"
    restore_backup(archive, volume_paths={"uploads": dest})
    assert (dest / "a.txt").read_text(encoding="utf-8") == "same"
    assert (dest / "b.txt").read_text(encoding="utf-8") == "same"


@pytest.mark.parametrize("volume_names", [[], ["other"]])
def test_restore_checks_volume_destinations_before_touching_postgres(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, volume_names: list[str]
):
    from boxxkite.backup import archive as archive_mod

    dump = tmp_path / "dump.sql"
    dump.write_text("SELECT 1;\n", encoding="utf-8")
    vol = _write_tree(tmp_path / "src", {"a.txt": "a"})
    archive = create_backup(tmp_path / "backup.tar.gz", postgres_dump=dump, volume_paths={"uploads": vol})
    restored: list[str] = []
    monkeypatch.setattr(archive_mod, "_run_psql_restore", lambda url, *_a, **_k: restored.append(url))

    with pytest.raises(BackupError, match="volume"):
        restore_backup(
            archive,
            database_url="postgresql://localhost/boxxkite",
            volume_paths={name: tmp_path / name for name in volume_names},
            confirm_key_available=True,
        )
    assert restored == []


def _fake_psql(monkeypatch: pytest.MonkeyPatch, script: str) -> None:
    """Run ``script`` in a real child process in place of psql."""
    from boxxkite.backup import archive as archive_mod

    real_popen = subprocess.Popen
    monkeypatch.setattr(archive_mod.shutil, "which", lambda _bin: "psql")
    monkeypatch.setattr(
        archive_mod.subprocess,
        "Popen",
        lambda _cmd, **kwargs: real_popen([sys.executable, "-c", script], **kwargs),
    )


def test_psql_restore_survives_more_output_than_a_pipe_holds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from boxxkite.backup.archive import _run_psql_restore

    # The child gives up by itself, so a deadlock fails this test instead of hanging the suite.
    _fake_psql(
        monkeypatch,
        "import os, sys, threading\n"
        "threading.Timer(10, os._exit, (9,)).start()\n"
        "sys.stdin.buffer.read()\n"
        "sys.stdout.write('COPY 1\\n' * 100_000); sys.stdout.flush()\n"
        "sys.stderr.write('NOTICE\\n' * 100_000); sys.stderr.flush()\n"
        "os._exit(0)\n",
    )
    dump = tmp_path / "dump.sql.gz"
    dump.write_bytes(gzip.compress(b"SELECT 1;\n"))
    _run_psql_restore("postgresql://localhost/boxxkite", dump, psql_bin="psql")


def test_psql_restore_reports_psql_error_when_it_exits_early(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from boxxkite.backup.archive import _run_psql_restore

    _fake_psql(monkeypatch, "import sys; sys.stderr.write('relation exists'); sys.exit(3)")
    dump = tmp_path / "dump.sql.gz"
    dump.write_bytes(gzip.compress(b"x" * 8_000_000))
    with pytest.raises(BackupError, match="psql restore failed: relation exists"):
        _run_psql_restore("postgresql://localhost/boxxkite", dump, psql_bin="psql")


def test_postgres_url_drops_sqlalchemy_driver():
    from boxxkite.backup.archive import _postgres_child_env_and_url

    env, url = _postgres_child_env_and_url("postgresql+asyncpg://alice:pw@localhost:5432/boxxkite")
    assert env == {"PGPASSWORD": "pw"}
    assert url == "postgresql://alice@localhost:5432/boxxkite"
