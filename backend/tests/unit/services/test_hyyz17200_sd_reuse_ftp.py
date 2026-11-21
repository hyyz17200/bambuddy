"""sd_reuse's rename and removal of older cached files against the mock FTPS server (listing, delete, RNFR/RNTO).

Here rather than with the other hyyz17200 tests because the server fixtures
live in this directory's conftest. No uploads: files are put in the server's
root directly, so the TLS-close problem of upload tests on Windows does not
apply.
"""

import ftplib
import threading
from unittest.mock import patch

import pytest

from backend.app.hyyz17200 import sd_reuse
from backend.app.services.bambu_ftp import ImplicitFTP_TLS

CACHE = sd_reuse.cache_name("0123456789abcdef" * 4)
CACHE_FILE = CACHE.lstrip("/")
OLD_FILE = "hyyz17200-last.bbcache"
OTHER_FILE = "hyyz17200-fedcba9876543210.bbcache"
FOREIGN = [
    "model.3mf",
    "hyyz17200-last.bbcache.3mf",
    "hyyz17200-last2.bbcache",
    "my-hyyz17200-last.bbcache",
    "hyyz17200-0123456789abcde.bbcache",
    "hyyz17200-0123456789abcdef0.bbcache",
    "hyyz17200-0123456789abcdeg.bbcache",
    "hyyz17200-notes.txt",
    "other.bbcache",
]


def _rename(source: str, target: str, size: int) -> str:
    return sd_reuse._rename_sync("127.0.0.1", "12345678", "X1C", 10.0, source, target, size, for_dispatch=False)


class TestRename:
    def test_keeps_a_file_and_puts_it_back(self, patch_ftp_port, ftp_root):
        (ftp_root / "job.3mf").write_bytes(b"x" * 100)

        assert _rename("/job.3mf", CACHE, 100) == "renamed"
        assert not (ftp_root / "job.3mf").exists()
        assert (ftp_root / CACHE_FILE).read_bytes() == b"x" * 100

        assert _rename(CACHE, "/job.3mf", 100) == "renamed"
        assert (ftp_root / "job.3mf").read_bytes() == b"x" * 100
        assert not (ftp_root / CACHE_FILE).exists()

    def test_replaces_the_previous_cache(self, patch_ftp_port, ftp_root):
        (ftp_root / CACHE_FILE).write_bytes(b"old")
        (ftp_root / "job.3mf").write_bytes(b"new!")

        assert _rename("/job.3mf", CACHE, 4) == "renamed"
        assert (ftp_root / CACHE_FILE).read_bytes() == b"new!"

    def test_a_missing_file(self, patch_ftp_port, ftp_root):
        assert _rename(CACHE, "/job.3mf", 100) == "missing"

    def test_a_different_size_is_not_touched(self, patch_ftp_port, ftp_root):
        (ftp_root / CACHE_FILE).write_bytes(b"x" * 99)

        assert _rename(CACHE, "/job.3mf", 100) == "size_mismatch"
        assert (ftp_root / CACHE_FILE).exists()
        assert not (ftp_root / "job.3mf").exists()


def _names(root) -> set[str]:
    return {path.name for path in root.iterdir() if path.is_file()}


class TestOlderCaches:
    """Storing a file removes the ones kept before it, and nothing else."""

    def test_both_names_go_and_foreign_files_stay(self, patch_ftp_port, ftp_root):
        for name in [OLD_FILE, OTHER_FILE, *FOREIGN]:
            (ftp_root / name).write_bytes(b"old")
        folder = "hyyz17200-aaaaaaaaaaaaaaaa.bbcache"
        (ftp_root / folder).mkdir()
        (ftp_root / "sub").mkdir()
        (ftp_root / "sub" / OLD_FILE).write_bytes(b"old")
        before = _names(ftp_root)
        (ftp_root / "job.3mf").write_bytes(b"new!")

        assert _rename("/job.3mf", CACHE, 4) == "renamed"

        assert _names(ftp_root) == before - {OLD_FILE, OTHER_FILE} | {CACHE_FILE}
        assert (ftp_root / folder).is_dir()
        assert (ftp_root / "sub" / OLD_FILE).exists()
        assert (ftp_root / CACHE_FILE).read_bytes() == b"new!"

    def test_putting_a_file_back_removes_nothing(self, patch_ftp_port, ftp_root):
        """Before a print no command is added."""
        for name in (OLD_FILE, CACHE_FILE):
            (ftp_root / name).write_bytes(b"new!")
        real = ImplicitFTP_TLS.putcmd
        sent = []

        def putcmd(self, line):
            sent.append(line)
            real(self, line)

        with patch.object(ImplicitFTP_TLS, "putcmd", putcmd):
            assert _rename(CACHE, "/job.3mf", 4) == "renamed"

        assert _names(ftp_root) == {OLD_FILE, "job.3mf"}
        writes = [line for line in sent if line.startswith(("DELE", "RNFR", "RNTO"))]
        assert writes == ["DELE /job.3mf", f"RNFR {CACHE}", "RNTO /job.3mf"]

    def test_nothing_is_removed_when_the_file_was_not_stored(self, patch_ftp_port, ftp_root):
        (ftp_root / OLD_FILE).write_bytes(b"old")
        assert _rename("/job.3mf", CACHE, 4) == "missing"
        assert _names(ftp_root) == {OLD_FILE}

    @pytest.mark.parametrize(
        ("error", "removed"),
        [
            (ftplib.error_perm("550 no"), {OTHER_FILE}),
            (ftplib.error_temp("450 busy"), {OTHER_FILE}),
            # The connection is gone: no further command.
            (TimeoutError("no answer"), set()),
            (EOFError(), set()),
            (ConnectionResetError(), set()),
        ],
    )
    def test_a_failed_removal_is_harmless_and_made_up_for_later(self, patch_ftp_port, ftp_root, error, removed):
        for name in (OLD_FILE, OTHER_FILE):
            (ftp_root / name).write_bytes(b"old")
        (ftp_root / "job.3mf").write_bytes(b"new!")
        real = ImplicitFTP_TLS.delete
        failed = []

        def delete(self, path):
            if path == f"/{OLD_FILE}":
                failed.append(path)
                raise error
            return real(self, path)

        entries = [{"name": name, "is_directory": False, "size": 4} for name in ("job.3mf", OLD_FILE, OTHER_FILE)]
        with (
            patch.object(ImplicitFTP_TLS, "delete", delete),
            patch.object(sd_reuse.BambuFTPClient, "list_files", return_value=entries),
        ):
            assert _rename("/job.3mf", CACHE, 4) == "renamed"

        assert failed == [f"/{OLD_FILE}"]
        assert _names(ftp_root) == {CACHE_FILE, OLD_FILE, OTHER_FILE} - removed

        # Printed again and stored again.
        assert _rename(CACHE, "/job.3mf", 4) == "renamed"
        assert _rename("/job.3mf", CACHE, 4) == "renamed"
        assert _names(ftp_root) == {CACHE_FILE}

    def test_told_to_stop_it_removes_nothing_more(self, patch_ftp_port, ftp_root):
        (ftp_root / OLD_FILE).write_bytes(b"old")
        (ftp_root / "job.3mf").write_bytes(b"new!")
        stop = threading.Event()
        real = ImplicitFTP_TLS.voidcmd

        def voidcmd(self, cmd):
            reply = real(self, cmd)
            if cmd.startswith("RNTO"):
                stop.set()
            return reply

        with patch.object(ImplicitFTP_TLS, "voidcmd", voidcmd):
            outcome = sd_reuse._rename_sync(
                "127.0.0.1", "12345678", "X1C", 10.0, "/job.3mf", CACHE, 4, for_dispatch=False, stop=stop
            )

        assert outcome == "renamed"
        assert _names(ftp_root) == {CACHE_FILE, OLD_FILE}
