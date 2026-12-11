"""
Install behaviour of the Argus Crypto Stack satellite. Offline: the download is faked, and HOME points at
a temporary directory so the real sidecar install is never touched.
"""
import os
import pytest

from argus import satellite_sys


@pytest.fixture
def acs(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    return satellite_sys.ArgusCryptoStack()


def test_every_pinned_triple_has_a_checksum_and_the_path_is_versioned(acs):
    assert acs.target_triple() in satellite_sys._acs_sha256
    assert os.path.basename(os.path.dirname(acs.install_path)) == acs.version
    assert not acs.check_installed()


def test_checksum_mismatch_installs_nothing_and_does_not_fall_back(acs, monkeypatch):
    def fake_download(self, url, filename, callback):
        with open(filename, "wb") as f:
            f.write(b"not the pinned library")

    monkeypatch.setattr(satellite_sys.networking.Session, "downloadFile", fake_download)
    monkeypatch.setattr(acs, "install_from_source", lambda: pytest.fail("must not build from source"))
    with pytest.raises(satellite_sys.ChecksumMismatch):
        acs.install()
    assert not acs.check_installed()


def test_failed_download_falls_back_to_source(acs, monkeypatch):
    def fail(self, url, filename, callback):
        raise OSError("offline")

    built = []
    monkeypatch.setattr(satellite_sys.networking.Session, "downloadFile", fail)
    monkeypatch.setattr(acs, "install_from_source", lambda: built.append(True))
    acs.install()
    assert built == [True]
