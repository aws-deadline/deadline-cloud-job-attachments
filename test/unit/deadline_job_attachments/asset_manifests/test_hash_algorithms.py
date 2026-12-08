# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.

"""Tests for file hashing and its read size."""

import io
from pathlib import Path
from unittest.mock import Mock, call, patch

import pytest
from xxhash import xxh3_128_hexdigest

from deadline.job_attachments.asset_manifests.hash_algorithms import HashAlgorithm, hash_file


@pytest.mark.parametrize(
    "size",
    [0, 1, 128 * 1024 - 1, 128 * 1024, 128 * 1024 + 1, 256 * 1024, 256 * 1024 + 17],
)
def test_hash_file_digest_across_chunk_boundaries(tmp_path: Path, size: int) -> None:
    data = (bytes(range(256)) * (size // 256 + 1))[:size]
    path = tmp_path / "asset.bin"
    path.write_bytes(data)

    assert hash_file(str(path), HashAlgorithm.XXH128) == xxh3_128_hexdigest(data)


@pytest.mark.parametrize("default_buffer_size", [8 * 1024, 128 * 1024, 1024 * 1024])
def test_hash_file_reads_128_kib_independent_of_python_default(
    monkeypatch: pytest.MonkeyPatch, default_buffer_size: int
) -> None:
    monkeypatch.setattr(io, "DEFAULT_BUFFER_SIZE", default_buffer_size)
    data = bytes(range(256)) * 512 + b"partial final chunk"
    stream = Mock(wraps=io.BytesIO(data))
    with patch("builtins.open") as mock_open:
        mock_open.return_value.__enter__.return_value = stream

        digest = hash_file("asset.bin", HashAlgorithm.XXH128)

    mock_open.assert_called_once_with("asset.bin", "rb")
    assert stream.read.call_args_list == [call(128 * 1024)] * 3
    assert digest == xxh3_128_hexdigest(data)
