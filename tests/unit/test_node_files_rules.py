"""Node file writers create missing parent directories and refuse overwrites."""

import json
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

from xian.node_setup import (
    write_json,
    write_toml,
)
from xian.toml_utils import load as load_toml


class NodeFileWriterRules(unittest.TestCase):
    def test_public_and_private_writes_create_missing_parents(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            public = Path(tmp_dir) / "a" / "b" / "public.toml"
            private = Path(tmp_dir) / "c" / "d" / "private.json"

            write_toml(public, {"key": "value"})
            write_json(private, {"secret": 1}, private=True)

            self.assertEqual(load_toml(public), {"key": "value"})
            self.assertEqual(json.loads(private.read_text(encoding="utf-8")), {"secret": 1})
            self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o600)

    def test_existing_file_is_kept_unless_overwrite_is_set(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "x.json"
            write_json(path, {"v": 1}, private=True)

            with self.assertRaises(FileExistsError):
                write_json(path, {"v": 2}, private=True)
            write_json(path, {"v": 3}, overwrite=True, private=True)

            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"v": 3})


def test_private_writer_creates_a_new_nested_parent_without_prior_setup(tmp_path):
    path = tmp_path / "new" / "nested" / "secret.json"

    write_json(path, {"key": "private"}, private=True)

    assert json.loads(path.read_text()) == {"key": "private"}
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700


def test_private_file_write_failure_preserves_the_previous_identity_bytes(tmp_path):
    key = tmp_path / "identity.json"
    write_json(key, {"priv_key": "original-key"}, private=True)
    original = key.read_bytes()

    with patch("xian.node_setup.os.fchmod", side_effect=OSError("injected filesystem failure")):
        with pytest.raises(OSError, match="injected filesystem failure"):
            write_json(key, {"priv_key": "replacement-key"}, overwrite=True, private=True)

    assert key.read_bytes() == original


def test_private_creation_does_not_replace_an_identity_created_while_staging(tmp_path):
    key = tmp_path / "identity.json"
    concurrent = b'{"priv_key":"concurrent-identity"}\n'

    with patch("xian.node_setup.os.fsync", side_effect=lambda _fd: key.write_bytes(concurrent)):
        with pytest.raises(FileExistsError):
            write_json(key, {"priv_key": "new-identity"}, private=True)

    assert key.read_bytes() == concurrent
