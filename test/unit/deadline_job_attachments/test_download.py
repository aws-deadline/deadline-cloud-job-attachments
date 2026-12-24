# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.

"""Tests for downloading files from the Job Attachment CAS."""

from __future__ import annotations

import os
import shutil
import stat

from collections import Counter
from dataclasses import dataclass, fields
from datetime import datetime
from io import BytesIO
import json
from contextlib import nullcontext
from pathlib import Path
import sys
import tempfile
from threading import Lock
from typing import Any, Callable, DefaultDict, List
from unittest.mock import MagicMock, call, patch

import boto3
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)
from botocore.stub import Stubber

import pytest

import deadline
from deadline.job_attachments.asset_manifests import HashAlgorithm
from deadline.job_attachments.asset_manifests.base_manifest import (
    BaseAssetManifest,
    BaseManifestPath as BaseManifestPath,
)
from deadline.job_attachments.asset_manifests.v2023_03_03 import (
    ManifestPath as ManifestPathv2023_03_03,
)
from deadline.job_attachments.asset_manifests.versions import ManifestVersion
from deadline.job_attachments.download import (
    OutputDownloader,
    download_file,
    download_files_from_manifests,
    download_files_in_directory,
    get_job_input_output_paths_by_asset_root,
    get_job_input_paths_by_asset_root,
    get_job_output_paths_by_asset_root,
    get_output_manifests_by_asset_root,
    get_manifest_from_s3,
    handle_existing_vfs,
    mount_vfs_from_manifests,
    merge_asset_manifests,
    _ensure_paths_within_directory,
    _get_asset_root_from_metadata,
    _get_manifests_by_session_action_id,
    _get_new_copy_file_path,
    _get_tasks_manifests_keys_from_s3,
    _list_s3_objects_with_error_handling,
    _merge_asset_manifests_sorted_asc_by_last_modified,
    VFS_CACHE_REL_PATH_IN_SESSION,
    VFS_MANIFEST_FOLDER_IN_SESSION,
    VFS_MANIFEST_FOLDER_PERMISSIONS,
    VFS_LOGS_FOLDER_IN_SESSION,
    WINDOWS_MAX_PATH_LENGTH,
    TEMP_DOWNLOAD_ADDED_CHARS_LENGTH,
)
from deadline.job_attachments import download
from deadline.job_attachments._aws import aws_clients
from deadline.job_attachments._utils import (
    WINDOWS_UNC_PATH_STRING_PREFIX,
    _get_long_path_compatible_path,
)
from deadline.job_attachments.exceptions import (
    AssetSyncError,
    JobAttachmentsError,
    JobAttachmentsS3ClientError,
    MissingAssetRootError,
    PathOutsideDirectoryError,
)
from deadline.job_attachments.models import (
    Attachments,
    FileConflictResolution,
    Job,
    JobAttachmentS3Settings,
    ManifestPathGroup,
    Queue,
)
from deadline.job_attachments.progress_tracker import (
    DownloadSummaryStatistics,
    ProgressReportMetadata,
    ProgressStatus,
    ProgressTracker,
)
from deadline.job_attachments.asset_manifests.decode import decode_manifest

from deadline.job_attachments.os_file_permission import (
    PosixFileSystemPermissionSettings,
    WindowsFileSystemPermissionSettings,
    WindowsPermissionEnum,
    _create_posix_directory_tree,
    _set_fs_permission_for_windows,
)
from deadline.job_attachments.api import human_readable_file_size

from .conftest import has_posix_target_user, has_posix_disjoint_user
from ..conftest import is_windows_non_admin


@dataclass
class Manifest:
    prefix: str
    manifests: bytes


MANIFESTS_v2022_03_03: List[Manifest] = [
    Manifest(
        "job-1/step-1/task-1-1/sessionaction-9-9/manifest1v2023-03-03_output",
        b'{"hashAlg":"xxh128","manifestVersion":"2023-03-03",'
        b'"paths":[{"hash":"test1","mtime":1234000000,"path":"test1.txt","size":1},'
        b'{"hash":"test2","mtime":1234000000,"path":"test/test2.txt","size":1}],'
        b'"totalSize":2}',
    ),
    Manifest(
        "job-1/step-1/task-1-1/sessionaction-9-9/manifest2v2023-03-03_output",
        b'{"hashAlg":"xxh128","manifestVersion":"2023-03-03",'
        b'"paths":[{"hash":"test3","mtime":1234000000,"path":"test/test3.txt","size":1},'
        b'{"hash":"test4","mtime":1234000000,"path":"test4.txt","size":1}],'
        b'"totalSize":2}',
    ),
    Manifest(
        "job-1/step-1/task-1-1/session-action-1/manifest2v2023-03-03_output",
        b'{"hashAlg":"xxh128","manifestVersion":"2023-03-03",'
        b'"paths":[{"hash":"test3","mtime":1234000000,"path":"test/test33.txt","size":1},'
        b'{"hash":"test4","mtime":1234000000,"path":"test44.txt","size":1}],'
        b'"totalSize":2}',
    ),
    Manifest(
        "job-1/step-1/task-1-11/session-action-9/manifest7v2023-03-03_output",
        b'{"hashAlg":"xxh128","manifestVersion":"2023-03-03",'
        b'"paths":[{"hash":"test13","mtime":1234000000,"path":"test13.txt","size":1},'
        b'{"hash":"test14","mtime":1234000000,"path":"test/test14.txt","size":1}],'
        b'"totalSize":2}',
    ),
    Manifest(
        "job-1/step-1/task-1-2/session-action-9/manifest3v2023-03-03_output",
        b'{"hashAlg":"xxh128","manifestVersion":"2023-03-03",'
        b'"paths":[{"hash":"test5","mtime":1234000000,"path":"test5.txt","size":1},'
        b'{"hash":"test6","mtime":1234000000,"path":"test/test6.txt","size":1}],'
        b'"totalSize":2}',
    ),
    Manifest(
        "job-1/step-2/task-2-3/session-action-9/manifest4v2023-03-03_output",
        b'{"hashAlg":"xxh128","manifestVersion":"2023-03-03",'
        b'"paths":[{"hash":"test7","mtime":1234000000,"path":"test7.txt","size":1},'
        b'{"hash":"test8","mtime":1234000000,"path":"test/test8.txt","size":1}],'
        b'"totalSize":2}',
    ),
    Manifest(
        "job-1/step-2/task-2-3/session-action-9/manifest5v2023-03-03_output",
        b'{"hashAlg":"xxh128","manifestVersion":"2023-03-03",'
        b'"paths":[{"hash":"test9","mtime":1234000000,"path":"test/test9.txt","size":1},'
        b'{"hash":"test10","mtime":1234000000,"path":"test10.txt","size":1}],'
        b'"totalSize":2}',
    ),
    Manifest(
        "job-1/step-2/task-2-3/session-action-1/manifest5v2023-03-03_output",
        b'{"hashAlg":"xxh128","manifestVersion":"2023-03-03",'
        b'"paths":[{"hash":"test9","mtime":1234000000,"path":"test/test99.txt","size":1},'
        b'{"hash":"test100","mtime":1234000000,"path":"test10.txt","size":1}],'
        b'"totalSize":2}',
    ),
    Manifest(
        "job-1/step-2/task-2-4/session-action-9/manifest6v2023-03-03_output",
        b'{"hashAlg":"xxh128","manifestVersion":"2023-03-03",'
        b'"paths":[{"hash":"test11","mtime":1234000000,"path":"test11.txt","size":1},'
        b'{"hash":"test12","mtime":1234000000,"path":"test/test12.txt","size":1}],'
        b'"totalSize":2}',
    ),
]

MANIFEST_VERSION_TO_MANIFESTS: dict[ManifestVersion, List[Manifest]] = {
    ManifestVersion.v2023_03_03: MANIFESTS_v2022_03_03,
}

INPUT_ASSET_MANIFESTS_V2023_03_03: List[Manifest] = [
    Manifest(
        "Inputs/0000/manifest_input",
        b'{"hashAlg":"xxh128","manifestVersion":"2023-03-03",'
        b'"paths":['
        b'{"hash":"input1","mtime":1234000000,"path":"inputs/input1.txt","size":1},'
        b'{"hash":"input2","mtime":1234000000,"path":"inputs/subdir/input2.txt","size":1},'
        b'{"hash":"input3","mtime":1234000000,"path":"inputs/subdir/input3.txt","size":1},'
        b'{"hash":"input4","mtime":1234000000,"path":"inputs/subdir/subdir2/input4.txt","size":1},'
        b'{"hash":"input5","mtime":1234000000,"path":"inputs/input5.txt","size":1}],'
        b'"totalSize":5}',
    ),
]

MANIFEST_VERSION_TO_INPUT_ASSET_MANIFESTS: dict[ManifestVersion, List[Manifest]] = {
    ManifestVersion.v2023_03_03: INPUT_ASSET_MANIFESTS_V2023_03_03,
}


def assert_download_task_output(
    s3_settings: JobAttachmentS3Settings,
    farm_id,
    queue_id,
    tmp_path: Path,
    expected_files: dict[str, List[Path]],
    expected_total_bytes: int,
    manifest_version: ManifestVersion,
):
    """
    Assert that the expected files are downloaded when download is called with a task id.
    """
    with patch(
        f"{deadline.__package__}.job_attachments.download._get_asset_root_from_metadata",
        return_value=str(tmp_path.resolve()),
    ):
        mock_on_downloading_files = MagicMock(return_value=True)

        output_downloader = OutputDownloader(
            s3_settings=s3_settings,
            farm_id=farm_id,
            queue_id=queue_id,
            job_id="job-1",
            step_id="step-1",
            task_id="task-1-1",
            session_action_id="sessionaction-9-9",
        )

        summary_statistics = output_downloader.download(
            on_downloading_files=mock_on_downloading_files,
        )

    check_expected_files_present(expected_files, tmp_path)

    check_manifest_version_v2023_mtime(manifest_version, tmp_path)

    assert_progress_tracker_values(
        manifest_version=manifest_version,
        summary_statistics=summary_statistics,
        expected_files=expected_files,
        expected_total_bytes=expected_total_bytes,
        mock_on_downloading_files=mock_on_downloading_files,
    )


def check_manifest_version_v2023_mtime(manifest_version, tmp_path):
    # Ensure that all the files from the 2023-03-03 manifest have had the correct mtime set.
    if manifest_version == ManifestVersion.v2023_03_03:
        assert all(path.stat().st_mtime == 1234 for path in tmp_path.glob("**/*") if path.is_file())


def assert_download_step_output(
    s3_settings: JobAttachmentS3Settings,
    farm_id,
    queue_id,
    tmp_path: Path,
    expected_files: dict[str, List[Path]],
    expected_total_bytes: int,
    manifest_version: ManifestVersion,
):
    """
    Assert that the expected files are downloaded when download is called with a step id.
    """
    with patch(
        f"{deadline.__package__}.job_attachments.download._get_asset_root_from_metadata",
        return_value=str(tmp_path.resolve()),
    ):
        mock_on_downloading_files = MagicMock(return_value=True)

        output_downloader = OutputDownloader(
            s3_settings=s3_settings,
            farm_id=farm_id,
            queue_id=queue_id,
            job_id="job-1",
            step_id="step-1",
            task_id=None,
        )

        summary_statistics = output_downloader.download(
            on_downloading_files=mock_on_downloading_files,
        )

    check_expected_files_present(expected_files, tmp_path)

    check_manifest_version_v2023_mtime(manifest_version, tmp_path)

    assert_progress_tracker_values(
        manifest_version=manifest_version,
        summary_statistics=summary_statistics,
        expected_files=expected_files,
        expected_total_bytes=expected_total_bytes,
        mock_on_downloading_files=mock_on_downloading_files,
    )


def assert_download_output(
    s3_settings: JobAttachmentS3Settings,
    farm_id,
    queue_id,
    tmp_path: Path,
    expected_files: dict[str, List[Path]],
    expected_total_bytes: int,
    manifest_version: ManifestVersion,
):
    """
    Assert that the expected files are downloaded when download is called.
    """
    with patch(
        f"{deadline.__package__}.job_attachments.download._get_asset_root_from_metadata",
        return_value=str(tmp_path.resolve()),
    ):
        mock_on_downloading_files = MagicMock(return_value=True)

        output_downloader = OutputDownloader(
            s3_settings=s3_settings,
            farm_id=farm_id,
            queue_id=queue_id,
            job_id="job-1",
            step_id=None,
            task_id=None,
        )
        summary_statistics = output_downloader.download(
            on_downloading_files=mock_on_downloading_files,
        )

    # Ensure that only the expected files are there and no extras.
    expected_files_set = set().union(*expected_files.values())
    assert expected_files_set == set([path for path in tmp_path.glob("**/*") if path.is_file()])
    check_manifest_version_v2023_mtime(manifest_version, tmp_path)

    assert_progress_tracker_values(
        manifest_version=manifest_version,
        summary_statistics=summary_statistics,
        expected_files=expected_files,
        expected_total_bytes=expected_total_bytes,
        mock_on_downloading_files=mock_on_downloading_files,
    )


def assert_download_files_in_directory(
    s3_settings: JobAttachmentS3Settings,
    attachments: Attachments,
    farm_id: str,
    queue_id: str,
    directory_path: str,
    tmp_path: Path,
    expected_files: dict[str, List[Path]],
    expected_total_bytes: int,
    manifest_version: ManifestVersion,
):
    """
    Assert that the expected files are downloaded when download_files_in_directory is called.
    """
    with patch(
        f"{deadline.__package__}.job_attachments.download._get_asset_root_from_metadata",
        return_value=str(tmp_path.resolve()),
    ):
        mock_on_downloading_files = MagicMock(return_value=True)

        summary_statistics = download_files_in_directory(
            s3_settings=s3_settings,
            attachments=attachments,
            farm_id=farm_id,
            queue_id=queue_id,
            job_id="job-1",
            directory_path=directory_path,
            local_download_dir=str(tmp_path.resolve()),
            on_downloading_files=mock_on_downloading_files,
        )

    check_expected_files_present(expected_files, tmp_path)

    assert_progress_tracker_values(
        manifest_version=manifest_version,
        summary_statistics=summary_statistics,
        expected_files=expected_files,
        expected_total_bytes=expected_total_bytes,
        mock_on_downloading_files=mock_on_downloading_files,
    )


def check_expected_files_present(expected_files, tmp_path):
    # Ensure that only the expected files are there and no extras.
    expected_files_set = set().union(*expected_files.values())
    assert expected_files_set == set([path for path in tmp_path.glob("**/*") if path.is_file()])


def assert_progress_tracker_values(
    manifest_version: ManifestVersion,
    summary_statistics: DownloadSummaryStatistics,
    expected_files: dict[str, List[Path]],
    expected_total_bytes: int,
    mock_on_downloading_files: MagicMock,
):
    readable_total_input_bytes = human_readable_file_size(expected_total_bytes)
    expected_files_set = set().union(*expected_files.values())
    file_counts_by_root_directory = {root: len(paths) for root, paths in expected_files.items()}

    if manifest_version == ManifestVersion.v2023_03_03:
        expected_progress_message_part = (
            f"Downloaded {readable_total_input_bytes} / {readable_total_input_bytes}"
            f" of {len(expected_files_set)} files (Transfer rate: "
        )
        expected_summary_statistics = DownloadSummaryStatistics(
            total_time=summary_statistics.total_time,
            total_files=len(expected_files_set),
            total_bytes=expected_total_bytes,
            processed_files=len(expected_files_set),
            processed_bytes=expected_total_bytes,
            skipped_files=0,
            skipped_bytes=0,
            transfer_rate=expected_total_bytes / summary_statistics.total_time,
            file_counts_by_root_directory=file_counts_by_root_directory,
            downloaded_files=sorted([str(path) for path in expected_files_set]),
        )
    else:
        # If the manifest version does not support `size` and `total_size` properties,
        # the progress is tracked in the number of files instead of bytes.
        expected_progress_message_part = (
            f"Downloaded {len(expected_files_set)}/{len(expected_files_set)} files"
        )
        expected_summary_statistics = DownloadSummaryStatistics(
            total_time=summary_statistics.total_time,
            total_files=len(expected_files_set),
            total_bytes=0,
            processed_files=len(expected_files_set),
            processed_bytes=0,
            skipped_files=0,
            skipped_bytes=0,
            transfer_rate=0.0,
            file_counts_by_root_directory=file_counts_by_root_directory,
            downloaded_files=sorted([str(path) for path in expected_files_set]),
        )

    actual_args, _ = mock_on_downloading_files.call_args
    actual_last_progress_report = actual_args[0]
    assert actual_last_progress_report.status == ProgressStatus.DOWNLOAD_IN_PROGRESS
    assert actual_last_progress_report.progress == 100.0
    assert expected_progress_message_part in actual_last_progress_report.progressMessage

    for attribute in fields(expected_summary_statistics):
        assert getattr(summary_statistics, attribute.name) == getattr(
            expected_summary_statistics, attribute.name
        )


def assert_download_output_with_task_id_and_no_step_id_throws_error(
    s3_settings: JobAttachmentS3Settings, farm_id, queue_id
):
    """
    Assert a JobAttachmentError is thrown when a task id is provided but step id is not.
    """
    with pytest.raises(JobAttachmentsError):
        mock_on_downloading_files = MagicMock(return_value=True)

        output_downloader = OutputDownloader(
            s3_settings=s3_settings,
            farm_id=farm_id,
            queue_id=queue_id,
            job_id="job-1",
            step_id=None,
            task_id="task-1-1",
        )
        output_downloader.download(
            on_downloading_files=mock_on_downloading_files,
        )


def assert_get_job_input_paths_by_asset_root(
    s3_settings: JobAttachmentS3Settings,
    attachments: Attachments,
    expected_files: dict[str, List[BaseManifestPath]],
    expected_total_bytes: int,
    manifest_version: ManifestVersion,
):
    """
    Assert that get_job_input_paths_by_asset_root returns a dict of (asset root, manifest path group) of all asset files.
    """
    with patch(
        f"{deadline.__package__}.job_attachments.download.get_job_output_paths_by_asset_root",
        return_value={
            "/tmp": ManifestPathGroup(
                total_bytes=100,
                files_by_hash_alg={
                    HashAlgorithm.XXH128: [
                        ManifestPathv2023_03_03(
                            path="outputs/output.txt", hash="outputhash", size=100, mtime=1234567
                        )
                    ],
                },
            )
        },
    ):
        paths_by_root = get_job_input_paths_by_asset_root(
            s3_settings=s3_settings,
            attachments=attachments,
        )
    assert len(paths_by_root) == len(expected_files)
    total_bytes = 0
    for root, path_group in paths_by_root.items():
        assert len(path_group.files_by_hash_alg) == 1  # assume only one hash alg
        assert path_group.files_by_hash_alg[HashAlgorithm.XXH128] == expected_files[root]
        total_bytes += path_group.total_bytes

    assert total_bytes == expected_total_bytes


def assert_get_job_output_paths_by_asset_root(
    s3_settings: JobAttachmentS3Settings,
    farm_id: str,
    queue_id: str,
    expected_files: dict[str, List[BaseManifestPath]],
    expected_total_bytes: int,
    manifest_version: ManifestVersion,
):
    """
    Assert that get_job_output_paths_by_asset_root returns a list of (hash, path) pairs of all output files.
    """
    with patch(
        f"{deadline.__package__}.job_attachments.download._get_asset_root_from_metadata",
        return_value="/test",
    ):
        paths_by_root = get_job_output_paths_by_asset_root(
            s3_settings=s3_settings, farm_id=farm_id, queue_id=queue_id, job_id="job-1"
        )

    assert len(paths_by_root) == len(expected_files)
    total_bytes = 0
    for root, path_group in paths_by_root.items():
        assert len(path_group.files_by_hash_alg) == 1  # assume only one hash alg
        assert path_group.files_by_hash_alg[HashAlgorithm.XXH128] == expected_files[root]
        total_bytes += path_group.total_bytes

    assert total_bytes == expected_total_bytes


def assert_get_job_output_paths_by_asset_root_when_no_asset_root_throws_error(
    farm_id: str,
    queue_id: str,
    s3_settings: JobAttachmentS3Settings,
):
    """
    Assert that get_job_output_paths_by_asset_root raises MissingAssetRootError when fail to get manifest.
    """
    with (
        patch(
            f"{deadline.__package__}.job_attachments.download._get_asset_root_from_metadata",
            return_value=None,
        ),
        pytest.raises(MissingAssetRootError) as raised_err,
    ):
        get_job_output_paths_by_asset_root(s3_settings, farm_id, queue_id, "job-1")
    assert "Failed to get asset root from metadata of output manifest:" in str(raised_err.value)


def assert_get_job_input_output_paths_by_asset_root(
    s3_settings: JobAttachmentS3Settings,
    attachments: Attachments,
    farm_id: str,
    queue_id: str,
    expected_files: dict[str, List[BaseManifestPath]],
    expected_total_bytes: int,
    manifest_version: ManifestVersion,
):
    """
    Assert that get_job_input_output_paths_by_asset_root returns a list of (hash, path) pairs of all
    asset files and output files.
    """
    with patch(
        f"{deadline.__package__}.job_attachments.download._get_asset_root_from_metadata",
        return_value="/tmp",
    ):
        paths_by_root = get_job_input_output_paths_by_asset_root(
            s3_settings, attachments, farm_id, queue_id, "job-1"
        )

    assert len(paths_by_root) == len(expected_files)
    total_bytes = 0
    for root, path_group in paths_by_root.items():
        assert len(path_group.files_by_hash_alg) == 1  # assume only one hash alg
        assert path_group.files_by_hash_alg[HashAlgorithm.XXH128] == expected_files[root]
        if manifest_version == ManifestVersion.v2023_03_03:
            total_bytes += path_group.total_bytes

    if manifest_version == ManifestVersion.v2023_03_03:
        assert total_bytes == expected_total_bytes


@pytest.mark.docker
@pytest.mark.parametrize("manifest_version", [ManifestVersion.v2023_03_03])
class TestFullDownload:
    """
    Tests for downloads from cas.
    """

    @pytest.fixture(autouse=True)
    def before_test(
        self,
        request,
        create_s3_bucket: Callable[[str], None],
        farm_id: str,
        queue_id: str,
        default_job_attachment_s3_settings: JobAttachmentS3Settings,
        default_queue: Queue,
        default_job: Job,
        create_get_queue_response: Callable[[Queue], dict[str, Any]],
        create_get_job_response: Callable[[Job], dict[str, Any]],
        manifest_version: ManifestVersion,
    ):
        """
        Setup the default queue and s3 bucket for all asset tests.
        Mark test with `no_setup` if you don't want this setup to run.
        """
        if "no_setup" in request.keywords:
            return

        self.job_attachment_settings = default_job_attachment_s3_settings
        self.queue = default_queue
        self.job = default_job
        self.queue_response = create_get_queue_response(self.queue)
        self.job_response = create_get_job_response(self.job)
        create_s3_bucket(default_job_attachment_s3_settings.s3BucketName)

        s3 = boto3.Session(region_name="us-west-2").resource("s3")  # pylint: disable=invalid-name
        bucket = s3.Bucket(self.job_attachment_settings.s3BucketName)

        for i in range(1, 15):
            bucket.upload_fileobj(
                BytesIO(b"a"),
                f"{self.job_attachment_settings.rootPrefix}/Data/test{i}.xxh128",
            )

        for i in range(1, 6):
            bucket.upload_fileobj(
                BytesIO(b"a"),
                f"{self.job_attachment_settings.rootPrefix}/Data/input{i}.xxh128",
            )

        for manifest in MANIFEST_VERSION_TO_MANIFESTS[manifest_version]:
            bucket.upload_fileobj(
                BytesIO(manifest.manifests),
                f"{self.job_attachment_settings.rootPrefix}/"
                f"Manifests/{farm_id}/{queue_id}/{manifest.prefix}",
            )

        for manifest in MANIFEST_VERSION_TO_INPUT_ASSET_MANIFESTS[manifest_version]:
            bucket.upload_fileobj(
                BytesIO(manifest.manifests),
                f"{self.job_attachment_settings.rootPrefix}/Manifests/{farm_id}/{queue_id}/{manifest.prefix}",
            )

        # Put random junk in the outputs prefix to make sure it isn't downloaded.
        bucket.upload_fileobj(
            BytesIO(b"a"),
            f"{self.job_attachment_settings.rootPrefix}/"
            f"Manifests/{farm_id}/{queue_id}/job-1/step-1/task-1-1/junk",
        )

        bucket.upload_fileobj(
            BytesIO(b"a"),
            f"{self.job_attachment_settings.rootPrefix}/"
            f"Manifests/{farm_id}/{queue_id}/job-1/step-1/junk.json",
        )

        bucket.upload_fileobj(
            BytesIO(b"a"),
            f"{self.job_attachment_settings.rootPrefix}/"
            f"Manifests/{farm_id}/{queue_id}/job-1/junk2.json",
        )

    INPUT_MANIFEST_PATHS_BY_ASSET_ROOT_v2023_03_03: list[BaseManifestPath] = [
        ManifestPathv2023_03_03(path="inputs/input1.txt", hash="input1", size=1, mtime=1234000000),
        ManifestPathv2023_03_03(
            path="inputs/subdir/input2.txt", hash="input2", size=1, mtime=1234000000
        ),
        ManifestPathv2023_03_03(
            path="inputs/subdir/input3.txt", hash="input3", size=1, mtime=1234000000
        ),
        ManifestPathv2023_03_03(
            path="inputs/subdir/subdir2/input4.txt", hash="input4", size=1, mtime=1234000000
        ),
        ManifestPathv2023_03_03(path="inputs/input5.txt", hash="input5", size=1, mtime=1234000000),
    ]
    INPUT_MANIFEST_VERSION_TO_ASSET_ROOT_PATHS: dict[ManifestVersion, list[BaseManifestPath]] = {
        ManifestVersion.v2023_03_03: INPUT_MANIFEST_PATHS_BY_ASSET_ROOT_v2023_03_03,
    }

    def test_get_job_input_paths_by_asset_root(self, manifest_version: ManifestVersion):
        assert self.job.attachments is not None
        assert_get_job_input_paths_by_asset_root(
            self.job_attachment_settings,
            self.job.attachments,
            {"/tmp": self.INPUT_MANIFEST_VERSION_TO_ASSET_ROOT_PATHS[manifest_version]},
            5,
            manifest_version,
        )

    MANIFEST_PATHS_BY_ASSET_ROOT_v2023_03_03: list[BaseManifestPath] = [
        ManifestPathv2023_03_03(path="test1.txt", hash="test1", size=1, mtime=1234000000),
        ManifestPathv2023_03_03(path="test/test2.txt", hash="test2", size=1, mtime=1234000000),
        ManifestPathv2023_03_03(path="test/test3.txt", hash="test3", size=1, mtime=1234000000),
        ManifestPathv2023_03_03(path="test4.txt", hash="test4", size=1, mtime=1234000000),
        ManifestPathv2023_03_03(path="test13.txt", hash="test13", size=1, mtime=1234000000),
        ManifestPathv2023_03_03(path="test/test14.txt", hash="test14", size=1, mtime=1234000000),
        ManifestPathv2023_03_03(path="test5.txt", hash="test5", size=1, mtime=1234000000),
        ManifestPathv2023_03_03(path="test/test6.txt", hash="test6", size=1, mtime=1234000000),
        ManifestPathv2023_03_03(path="test7.txt", hash="test7", size=1, mtime=1234000000),
        ManifestPathv2023_03_03(path="test/test8.txt", hash="test8", size=1, mtime=1234000000),
        ManifestPathv2023_03_03(path="test/test9.txt", hash="test9", size=1, mtime=1234000000),
        ManifestPathv2023_03_03(path="test10.txt", hash="test10", size=1, mtime=1234000000),
        ManifestPathv2023_03_03(path="test11.txt", hash="test11", size=1, mtime=1234000000),
        ManifestPathv2023_03_03(path="test/test12.txt", hash="test12", size=1, mtime=1234000000),
    ]

    MANIFEST_VERSION_TO_ASSET_ROOT_PATHS: dict[ManifestVersion, list[BaseManifestPath]] = {
        ManifestVersion.v2023_03_03: MANIFEST_PATHS_BY_ASSET_ROOT_v2023_03_03,
    }

    def test_get_job_output_paths_by_asset_root(
        self, farm_id, queue_id, manifest_version: ManifestVersion
    ):
        assert_get_job_output_paths_by_asset_root(
            self.job_attachment_settings,
            farm_id,
            queue_id,
            {"/test": self.MANIFEST_VERSION_TO_ASSET_ROOT_PATHS[manifest_version]},
            14,
            manifest_version,
        )

    def test_get_job_outputs_paths_by_asset_root_when_no_asset_root(self, farm_id, queue_id):
        assert_get_job_output_paths_by_asset_root_when_no_asset_root_throws_error(
            farm_id, queue_id, self.job_attachment_settings
        )

    def test_get_job_input_output_paths_by_asset_root(
        self, farm_id, queue_id, manifest_version: ManifestVersion
    ):
        assert self.job.attachments is not None
        assert_get_job_input_output_paths_by_asset_root(
            self.job_attachment_settings,
            self.job.attachments,
            farm_id,
            queue_id,
            {
                "/tmp": self.INPUT_MANIFEST_VERSION_TO_ASSET_ROOT_PATHS[manifest_version]
                + self.MANIFEST_VERSION_TO_ASSET_ROOT_PATHS[manifest_version],
            },
            19,
            manifest_version,
        )

    EXPECTED_DOWNLOAD_FILE_PATHS_RELATIVE = [
        "inputs/input1.txt",
        "inputs/subdir/input2.txt",
        "inputs/subdir/input3.txt",
        "inputs/subdir/subdir2/input4.txt",
        "inputs/input5.txt",
    ]

    TARGET_PERMISSION_CHANGE_PATHS_RELATIVE = [
        "inputs/input1.txt",
        ".",
        "inputs",
        "inputs/subdir/input2.txt",
        "inputs/subdir",
        "inputs/subdir/input3.txt",
        "inputs/subdir/subdir2/input4.txt",
        "inputs/subdir/subdir2",
        "inputs/input5.txt",
    ]

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="This test is for testing file permission changes in Posix-based OS.",
    )
    def test_download_files_from_manifests_with_fs_permission_settings_posix(
        self,
        tmp_path: Path,
        manifest_version: ManifestVersion,
    ):
        """
        Tests whether the files listed in the given manifest are downloaded correctly from the
        S3 bucket. Also, verifies that the functions for changing file ownership and permissions
        (i.e., chown & chmod for POSIX) are correctly called with the given permission settings.
        """
        manifest_str = MANIFEST_VERSION_TO_INPUT_ASSET_MANIFESTS[manifest_version][
            0
        ].manifests.decode("utf-8")
        manifest = decode_manifest(manifest_str)
        manifests_by_root = {str(tmp_path): manifest}

        fs_permission_settings = PosixFileSystemPermissionSettings(
            os_user="test-user",
            os_group="test-group",
            dir_mode=0o20,
            file_mode=0o20,
        )

        mock_on_downloading_files = MagicMock(return_value=True)

        # IF
        with patch("shutil.chown") as mock_chown, patch("os.chmod") as mock_chmod:
            _ = download_files_from_manifests(
                s3_bucket=self.job_attachment_settings.s3BucketName,
                manifests_by_root=manifests_by_root,
                cas_prefix=self.job_attachment_settings.full_cas_prefix(),
                fs_permission_settings=fs_permission_settings,
                on_downloading_files=mock_on_downloading_files,
            )

        # THEN
        # Ensure that `chown` and `chmod` are properly called with the given permission settings
        # for the downloaded files (and directory) paths.
        expected_changed_paths = [
            tmp_path / rel_path for rel_path in self.TARGET_PERMISSION_CHANGE_PATHS_RELATIVE
        ]

        chown_expected_calls = [
            str(call(path, group="test-group")) for path in expected_changed_paths
        ]
        chown_actual_calls = [str(call_args) for call_args in mock_chown.call_args_list]
        assert Counter(chown_actual_calls) == Counter(chown_expected_calls)

        chmod_expected_calls = [
            str(call(path, path.stat().st_mode | 0o20)) for path in expected_changed_paths
        ]
        chmod_actual_calls = [str(call_args) for call_args in mock_chmod.call_args_list]
        assert Counter(chmod_actual_calls) == Counter(chmod_expected_calls)

        # Ensure that only the expected files are there and no extras.
        expected_files = [
            tmp_path / rel_path for rel_path in self.EXPECTED_DOWNLOAD_FILE_PATHS_RELATIVE
        ]
        assert set(expected_files) == set(
            [path for path in tmp_path.glob("**/*") if path.is_file()]
        )

    @pytest.mark.skipif(
        sys.platform != "win32",
        reason="This test is for testing file permission changes in Windows.",
    )
    def test_download_files_from_manifests_with_fs_permission_settings_windows(
        self,
        tmp_path: Path,
        manifest_version: ManifestVersion,
    ):
        """
        Tests whether the files listed in the given manifest are downloaded correctly from the
        S3 bucket. Also, verifies that the function for changing file ownership and permissions
        is correctly called with the given permission settings.
        """
        manifest_str = MANIFEST_VERSION_TO_INPUT_ASSET_MANIFESTS[manifest_version][
            0
        ].manifests.decode("utf-8")
        manifest = decode_manifest(manifest_str)
        manifests_by_root = {str(tmp_path): manifest}

        fs_permission_settings = WindowsFileSystemPermissionSettings(
            os_user="test-user",
            dir_mode=WindowsPermissionEnum.FULL_CONTROL,
            file_mode=WindowsPermissionEnum.FULL_CONTROL,
        )

        mock_on_downloading_files = MagicMock(return_value=True)

        # IF
        with patch(
            f"{deadline.__package__}.job_attachments.os_file_permission._change_permission_for_windows"
        ) as mock_change_permission:
            _ = download_files_from_manifests(
                s3_bucket=self.job_attachment_settings.s3BucketName,
                manifests_by_root=manifests_by_root,
                cas_prefix=self.job_attachment_settings.full_cas_prefix(),
                fs_permission_settings=fs_permission_settings,
                on_downloading_files=mock_on_downloading_files,
            )

        # THEN
        # Ensure that `_change_permission_for_windows` are properly called with the given
        # permission settings for the downloaded files (and directory) paths.
        expected_changed_paths = [
            tmp_path / rel_path for rel_path in self.TARGET_PERMISSION_CHANGE_PATHS_RELATIVE
        ]

        mock_change_permission_expected_calls = [
            str(
                call(
                    str(path),
                    "test-user",
                    WindowsPermissionEnum.FULL_CONTROL,
                )
            )
            for path in expected_changed_paths
        ]
        mock_change_permission_actual_calls = [
            str(call_args) for call_args in mock_change_permission.call_args_list
        ]
        assert Counter(mock_change_permission_actual_calls) == Counter(
            mock_change_permission_expected_calls
        )

        # Ensure that only the expected files are there and no extras.
        expected_files = [
            tmp_path / rel_path for rel_path in self.EXPECTED_DOWNLOAD_FILE_PATHS_RELATIVE
        ]
        assert set(expected_files) == set(
            [path for path in tmp_path.glob("**/*") if path.is_file()]
        )

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="This test is for testing file permission changes in Posix-based OS.",
    )
    @pytest.mark.xfail(
        not (has_posix_target_user() and has_posix_disjoint_user()),
        reason="Must be running inside of the sudo_environment testing container.",
    )
    def test_download_files_from_manifests_have_correct_group_posix(
        self,
        tmp_path: Path,
        manifest_version: ManifestVersion,
        posix_target_group: str,
        posix_disjoint_group: str,
    ):
        """
        Tests whether the file system ownership and permissions of the downloaded files
        are correctly changed on POSIX-based environment.
        """
        import grp

        # Creates some files in the root directory that were not downloaded by Job Attachment.
        Path(tmp_path / "inputs/subdir/subdir2").mkdir(parents=True, exist_ok=True)
        random_paths = [
            tmp_path / "not_asset.txt",
            tmp_path / "inputs/not_asset.txt",
            tmp_path / "inputs/subdir/not_asset.txt",
            tmp_path / "inputs/subdir/subdir2/not_asset.txt",
        ]
        for path in random_paths:
            with open(str(path), "w") as f:
                f.write("I am a pre-existing file, not downloaded by Job Attachment.")

        manifest_str = MANIFEST_VERSION_TO_INPUT_ASSET_MANIFESTS[manifest_version][
            0
        ].manifests.decode("utf-8")
        manifest = decode_manifest(manifest_str)
        manifests_by_root = {str(tmp_path): manifest}

        fs_permission_settings = PosixFileSystemPermissionSettings(
            os_user="test-user",
            os_group=posix_target_group,
            dir_mode=0o20,
            file_mode=0o20,
        )

        mock_on_downloading_files = MagicMock(return_value=True)

        # IF
        _ = download_files_from_manifests(
            s3_bucket=self.job_attachment_settings.s3BucketName,
            manifests_by_root=manifests_by_root,
            cas_prefix=self.job_attachment_settings.full_cas_prefix(),
            fs_permission_settings=fs_permission_settings,
            on_downloading_files=mock_on_downloading_files,
        )

        # THEN
        expected_changed_paths = [
            tmp_path / rel_path for rel_path in self.TARGET_PERMISSION_CHANGE_PATHS_RELATIVE
        ]

        # Verify that the group ownership and permissions of files downloaded through Job Attachment
        # have been appropriately modified.
        # Also, confirm that a permission error occurs when attempting to change the group ownership
        # of those files to a group other than the target group.
        for path in expected_changed_paths:
            file_stat = os.stat(str(path))
            updated_mode = file_stat.st_mode
            assert updated_mode == updated_mode | 0o20

            updated_group_name = grp.getgrgid(file_stat.st_gid).gr_name  # type: ignore
            assert updated_group_name == posix_target_group

            with pytest.raises(PermissionError):
                shutil.chown(path, group=posix_disjoint_group)

        # For the files that were not downloaded through Job Attachment, confirm that the group ownership
        # has not been changed to the target group.
        for path in random_paths:
            group_name = grp.getgrgid(os.stat(str(path)).st_gid).gr_name  # type: ignore
            assert group_name != posix_target_group

    @pytest.mark.skipif(
        sys.platform != "win32",
        reason="This test is for testing file permission changes in Windows.",
    )
    def test_download_files_from_manifests_have_correct_group_windows(
        self,
        tmp_path: Path,
        manifest_version: ManifestVersion,
    ):
        """
        Tests whether the file system ownership and permissions of the downloaded files
        are correctly changed on Windows environment.
        """
        import win32security
        import ntsecuritycon

        # Creates some files in the root directory that were not downloaded by Job Attachment.
        Path(tmp_path / "inputs/subdir/subdir2").mkdir(parents=True, exist_ok=True)
        random_paths = [
            tmp_path / "not_asset.txt",
            tmp_path / "inputs/not_asset.txt",
            tmp_path / "inputs/subdir/not_asset.txt",
            tmp_path / "inputs/subdir/subdir2/not_asset.txt",
        ]
        for path in random_paths:
            with open(str(path), "w") as f:
                f.write("I am a pre-existing file, not downloaded by Job Attachment.")

        manifest_str = MANIFEST_VERSION_TO_INPUT_ASSET_MANIFESTS[manifest_version][
            0
        ].manifests.decode("utf-8")
        manifest = decode_manifest(manifest_str)
        manifests_by_root = {str(tmp_path): manifest}

        # Use a builtin user 'Guest', so we can expect it to exist on any Windows machine
        fs_permission_settings = WindowsFileSystemPermissionSettings(
            os_user="Guest",
            dir_mode=WindowsPermissionEnum.FULL_CONTROL,
            file_mode=WindowsPermissionEnum.FULL_CONTROL,
        )

        mock_on_downloading_files = MagicMock(return_value=True)

        # IF
        _ = download_files_from_manifests(
            s3_bucket=self.job_attachment_settings.s3BucketName,
            manifests_by_root=manifests_by_root,
            cas_prefix=self.job_attachment_settings.full_cas_prefix(),
            fs_permission_settings=fs_permission_settings,
            on_downloading_files=mock_on_downloading_files,
        )

        # THEN
        expected_changed_paths = [
            tmp_path / rel_path for rel_path in self.TARGET_PERMISSION_CHANGE_PATHS_RELATIVE
        ]

        # Verify that the user ownership and permissions of files downloaded through Job Attachment
        # have been appropriately modified.
        for path in expected_changed_paths:
            # Get the file's security information
            sd = win32security.GetFileSecurity(str(path), win32security.DACL_SECURITY_INFORMATION)
            # Get the discretionary access control list (DACL)
            dacl = sd.GetSecurityDescriptorDacl()
            # Get the permissions info from ACE
            permission_mapping: dict[str, int] = {}
            for ace_no in range(dacl.GetAceCount()):
                trustee_sid = dacl.GetAce(ace_no)[2]
                trustee_name, _, _ = win32security.LookupAccountSid(None, trustee_sid)
                if trustee_name:
                    trustee = {
                        "TrusteeForm": win32security.TRUSTEE_IS_SID,
                        "TrusteeType": win32security.TRUSTEE_IS_USER,
                        "Identifier": trustee_sid,
                    }
                    result = dacl.GetEffectiveRightsFromAcl(trustee)
                    permission_mapping[trustee_name] = result
            assert "Guest" in permission_mapping
            assert permission_mapping["Guest"] == ntsecuritycon.FILE_ALL_ACCESS

    def test_download_task_output(
        self, farm_id, queue_id, tmp_path: Path, manifest_version: ManifestVersion
    ):
        assert_download_task_output(
            self.job_attachment_settings,
            farm_id,
            queue_id,
            tmp_path,
            expected_files={
                str(tmp_path): [
                    tmp_path / "test1.txt",
                    tmp_path / "test" / "test2.txt",
                    tmp_path / "test" / "test3.txt",
                    tmp_path / "test4.txt",
                ]
            },
            expected_total_bytes=4,
            manifest_version=manifest_version,
        )

    def test_download_step_output(
        self, farm_id, queue_id, tmp_path: Path, manifest_version: ManifestVersion
    ):
        assert_download_step_output(
            self.job_attachment_settings,
            farm_id,
            queue_id,
            tmp_path,
            expected_files={
                str(tmp_path): [
                    tmp_path / "test1.txt",
                    tmp_path / "test" / "test2.txt",
                    tmp_path / "test" / "test3.txt",
                    tmp_path / "test4.txt",
                    tmp_path / "test13.txt",
                    tmp_path / "test" / "test14.txt",
                    tmp_path / "test5.txt",
                    tmp_path / "test" / "test6.txt",
                ]
            },
            expected_total_bytes=8,
            manifest_version=manifest_version,
        )

    def test_download_output(
        self, farm_id, queue_id, tmp_path: Path, manifest_version: ManifestVersion
    ):
        assert_download_output(
            self.job_attachment_settings,
            farm_id,
            queue_id,
            tmp_path,
            expected_files={
                str(tmp_path): [
                    tmp_path / "test1.txt",
                    tmp_path / "test" / "test2.txt",
                    tmp_path / "test" / "test3.txt",
                    tmp_path / "test4.txt",
                    tmp_path / "test13.txt",
                    tmp_path / "test" / "test14.txt",
                    tmp_path / "test5.txt",
                    tmp_path / "test" / "test6.txt",
                    tmp_path / "test7.txt",
                    tmp_path / "test" / "test8.txt",
                    tmp_path / "test" / "test9.txt",
                    tmp_path / "test10.txt",
                    tmp_path / "test11.txt",
                    tmp_path / "test" / "test12.txt",
                ]
            },
            expected_total_bytes=14,
            manifest_version=manifest_version,
        )

    def test_download_files_in_directory(
        self, farm_id, queue_id, tmp_path: Path, manifest_version: ManifestVersion
    ):
        assert self.job.attachments is not None
        assert_download_files_in_directory(
            self.job_attachment_settings,
            self.job.attachments,
            farm_id,
            queue_id,
            "test",
            tmp_path,
            expected_files={
                str(tmp_path): [
                    tmp_path / "test" / "test2.txt",
                    tmp_path / "test" / "test3.txt",
                    tmp_path / "test" / "test14.txt",
                    tmp_path / "test" / "test6.txt",
                    tmp_path / "test" / "test8.txt",
                    tmp_path / "test" / "test9.txt",
                    tmp_path / "test" / "test12.txt",
                ]
            },
            expected_total_bytes=7,
            manifest_version=manifest_version,
        )

    def test_OutputDownloader_get_paths_by_root(
        self,
        farm_id,
        queue_id,
        tmp_path: Path,
    ):
        with patch(
            f"{deadline.__package__}.job_attachments.download._get_asset_root_from_metadata",
            return_value=str(tmp_path.resolve()),
        ):
            output_downloader = OutputDownloader(
                s3_settings=self.job_attachment_settings,
                farm_id=farm_id,
                queue_id=queue_id,
                job_id="job-1",
                step_id=None,
                task_id=None,
            )

        assert output_downloader.get_paths_by_root() == {
            str(tmp_path.resolve()): [
                "test/test12.txt",
                "test/test14.txt",
                "test/test2.txt",
                "test/test3.txt",
                "test/test6.txt",
                "test/test8.txt",
                "test/test9.txt",
                "test1.txt",
                "test10.txt",
                "test11.txt",
                "test13.txt",
                "test4.txt",
                "test5.txt",
                "test7.txt",
            ]
        }

    def test_OutputDownloader_set_root_path(self, farm_id, queue_id, tmp_path: Path):
        with patch(
            f"{deadline.__package__}.job_attachments.download._get_asset_root_from_metadata",
            return_value=str(tmp_path.resolve()),
        ):
            output_downloader = OutputDownloader(
                s3_settings=self.job_attachment_settings,
                farm_id=farm_id,
                queue_id=queue_id,
                job_id="job-1",
                step_id=None,
                task_id=None,
            )

        new_root_path = "/new_root_path" if sys.platform != "win32" else "C:\\new_root_path"

        output_downloader.set_root_path(
            original_root=str(tmp_path.resolve()), new_root=new_root_path
        )

        assert output_downloader.get_paths_by_root() == {
            new_root_path: [
                "test/test12.txt",
                "test/test14.txt",
                "test/test2.txt",
                "test/test3.txt",
                "test/test6.txt",
                "test/test8.txt",
                "test/test9.txt",
                "test1.txt",
                "test10.txt",
                "test11.txt",
                "test13.txt",
                "test4.txt",
                "test5.txt",
                "test7.txt",
            ]
        }

    @pytest.mark.skipif(
        is_windows_non_admin(),
        reason="Windows requires Admin to create symlinks, skipping this test.",
    )
    def test_OutputDownloader_set_root_path_with_symlinks(self, farm_id, queue_id, tmp_path: Path):
        """
        Test that when a symlink path containing '..' is used as a new root. Without
        resolving the symlink target, the absolute path with ".." removed is stored.
        """
        with patch(
            f"{deadline.__package__}.job_attachments.download._get_asset_root_from_metadata",
            return_value=str(tmp_path.resolve()),
        ):
            output_downloader = OutputDownloader(
                s3_settings=self.job_attachment_settings,
                farm_id=farm_id,
                queue_id=queue_id,
                job_id="job-1",
                step_id="step-1",
                task_id="task-1-1",
                session_action_id="sessionaction-9-9",
            )

        target_path = tmp_path / "target"
        target_path.mkdir()
        sym_path = tmp_path / "subfolder/../symlink_folder"
        sym_path.parent.mkdir(parents=True, exist_ok=True)
        sym_path.symlink_to(target_path, target_is_directory=True)
        output_downloader.set_root_path(
            original_root=str(tmp_path.resolve()), new_root=str(sym_path)
        )

        assert output_downloader.get_paths_by_root() == {
            str(tmp_path / "symlink_folder"): [
                "test/test2.txt",
                "test/test3.txt",
                "test1.txt",
                "test4.txt",
            ]
        }

    def test_OutputDownloader_set_root_path_wrong_root_throws_exception(
        self, farm_id, queue_id, tmp_path: Path
    ):
        """
        Assert a ValueError is thrown when given a non-existent root path.
        """
        with patch(
            f"{deadline.__package__}.job_attachments.download._get_asset_root_from_metadata",
            return_value=str(tmp_path.resolve()),
        ):
            output_downloader = OutputDownloader(
                s3_settings=self.job_attachment_settings,
                farm_id=farm_id,
                queue_id=queue_id,
                job_id="job-1",
                step_id=None,
                task_id=None,
            )

        with pytest.raises(ValueError):
            output_downloader.set_root_path(original_root="/wrong_root", new_root="/new_root_path")

    def test_OutputDownloader_download_when_skip(self, farm_id, queue_id, tmp_path: Path):
        """
        When path conflicts occur during file download and the resolution method is set to SKIP,
        test whether the files has actually been skipped.
        Note: This test relies on `st_ctime` for checking if a file has been skipped. On Linux,
        `st_ctime` represents the time of the last metadata change, but on Windows, it represents
        the file creation time. So the skipping verification is only available on Linux.
        """
        expected_files, output_downloader = self.download_outputs_check_expected_files_exist(
            farm_id, queue_id, tmp_path
        )
        # Record the last metadata modification times for each file.
        modified_time_before_second_trial = [path.stat().st_ctime for path in expected_files]
        # Re-download the files with the SKIP option.
        output_downloader.download(file_conflict_resolution=FileConflictResolution.SKIP)
        # Check that no additional files were added during the second download.
        assert set(expected_files) == set(
            [path for path in tmp_path.glob("**/*") if path.is_file()]
        )

        # (Test only on Linux system) Record the last metadata modification times again.
        # Since the second download with the SKIP option should have skipped the files,
        # the modification times should be the same before and after the second download.
        if sys.platform == "linux":
            modified_time_after_second_trial = [path.stat().st_ctime for path in expected_files]
            assert modified_time_before_second_trial == modified_time_after_second_trial

    def download_outputs_check_expected_files_exist(self, farm_id, queue_id, tmp_path):
        expected_files = [
            tmp_path / "test1.txt",
            tmp_path / "test" / "test2.txt",
            tmp_path / "test" / "test3.txt",
            tmp_path / "test4.txt",
            tmp_path / "test13.txt",
            tmp_path / "test" / "test14.txt",
            tmp_path / "test5.txt",
            tmp_path / "test" / "test6.txt",
            tmp_path / "test7.txt",
            tmp_path / "test" / "test8.txt",
            tmp_path / "test" / "test9.txt",
            tmp_path / "test10.txt",
            tmp_path / "test11.txt",
            tmp_path / "test" / "test12.txt",
        ]
        with patch(
            f"{deadline.__package__}.job_attachments.download._get_asset_root_from_metadata",
            return_value=str(tmp_path.resolve()),
        ):
            output_downloader = OutputDownloader(
                s3_settings=self.job_attachment_settings,
                farm_id=farm_id,
                queue_id=queue_id,
                job_id="job-1",
                step_id=None,
                task_id=None,
            )
        # First download the files and check if the files are there.
        # (Ensure that only the expected files are there and no extras.)
        output_downloader.download()
        assert set(expected_files) == set(
            [path for path in tmp_path.glob("**/*") if path.is_file()]
        )
        return expected_files, output_downloader

    def test_OutputDownloader_download_when_overwrite(self, farm_id, queue_id, tmp_path: Path):
        """
        When path conflicts occur during file download and the resolution method is set to OVERWRITE,
        test whether the files has actually been overwritten.
        Note: This test relies on `st_ctime` for checking if a file has been overwritten. On Linux,
        `st_ctime` represents the time of the last metadata change, but on Windows, it represents
        the file creation time. So the overwriting verification is only available on Linux.
        """
        expected_files, output_downloader = self.download_outputs_check_expected_files_exist(
            farm_id, queue_id, tmp_path
        )
        # Record the last metadata modification times for each file.
        modified_time_before_overwrite = [path.stat().st_ctime for path in expected_files]
        # Re-download the files with the OVERWRITE option.
        output_downloader.download(file_conflict_resolution=FileConflictResolution.OVERWRITE)
        # Check that no additional files were added during the second download.
        assert set(expected_files) == set(
            [path for path in tmp_path.glob("**/*") if path.is_file()]
        )

        # (Test only on Linux system) Record the last metadata modification times again.
        # The modification times before and after the second download should be different.
        if sys.platform == "linux":
            modified_time_after_overwrite = [path.stat().st_ctime for path in expected_files]
            for time_before, time_after in zip(
                modified_time_before_overwrite, modified_time_after_overwrite
            ):
                assert time_before < time_after

    def test_OutputDownloader_download_when_create_copy(self, farm_id, queue_id, tmp_path: Path):
        expected_files = [
            tmp_path / "test1.txt",
            tmp_path / "test" / "test2.txt",
            tmp_path / "test" / "test3.txt",
            tmp_path / "test4.txt",
            tmp_path / "test13.txt",
            tmp_path / "test" / "test14.txt",
            tmp_path / "test5.txt",
            tmp_path / "test" / "test6.txt",
            tmp_path / "test7.txt",
            tmp_path / "test" / "test8.txt",
            tmp_path / "test" / "test9.txt",
            tmp_path / "test10.txt",
            tmp_path / "test11.txt",
            tmp_path / "test" / "test12.txt",
        ]

        expected_files_after_create_copy = [
            tmp_path / "test1 (1).txt",
            tmp_path / "test" / "test2 (1).txt",
            tmp_path / "test" / "test3 (1).txt",
            tmp_path / "test4 (1).txt",
            tmp_path / "test13 (1).txt",
            tmp_path / "test" / "test14 (1).txt",
            tmp_path / "test5 (1).txt",
            tmp_path / "test" / "test6 (1).txt",
            tmp_path / "test7 (1).txt",
            tmp_path / "test" / "test8 (1).txt",
            tmp_path / "test" / "test9 (1).txt",
            tmp_path / "test10 (1).txt",
            tmp_path / "test11 (1).txt",
            tmp_path / "test" / "test12 (1).txt",
        ]

        expected_files_after_create_copy.extend(expected_files)

        with patch(
            f"{deadline.__package__}.job_attachments.download._get_asset_root_from_metadata",
            return_value=str(tmp_path.resolve()),
        ):
            output_downloader = OutputDownloader(
                s3_settings=self.job_attachment_settings,
                farm_id=farm_id,
                queue_id=queue_id,
                job_id="job-1",
                step_id=None,
                task_id=None,
            )

        # First download the files and check if the files are there.
        output_downloader.download()
        assert set(expected_files) == set(
            [path for path in tmp_path.glob("**/*") if path.is_file()]
        )
        # Re-download the files with the CREATE_COPY option.
        output_downloader.download(file_conflict_resolution=FileConflictResolution.CREATE_COPY)
        assert set(expected_files_after_create_copy) == set(
            [path for path in tmp_path.glob("**/*") if path.is_file()]
        )

    def test_OutputDownloader_download_unknown_resolution_throws_exception(
        self, farm_id, queue_id, tmp_path: Path
    ):
        with patch(
            f"{deadline.__package__}.job_attachments.download._get_asset_root_from_metadata",
            return_value=str(tmp_path.resolve()),
        ):
            output_downloader = OutputDownloader(
                s3_settings=self.job_attachment_settings,
                farm_id=farm_id,
                queue_id=queue_id,
                job_id="job-1",
                step_id=None,
                task_id=None,
            )

        output_downloader.download()
        with pytest.raises(ValueError):
            output_downloader.download(file_conflict_resolution=FileConflictResolution(99))

    def test_OutputDownloader_download_to_new_asset_root(self, farm_id, queue_id, tmp_path: Path):
        expected_files = [
            tmp_path / "test1.txt",
            tmp_path / "test" / "test2.txt",
            tmp_path / "test" / "test3.txt",
            tmp_path / "test4.txt",
            tmp_path / "test13.txt",
            tmp_path / "test" / "test14.txt",
            tmp_path / "test5.txt",
            tmp_path / "test" / "test6.txt",
            tmp_path / "test7.txt",
            tmp_path / "test" / "test8.txt",
            tmp_path / "test" / "test9.txt",
            tmp_path / "test10.txt",
            tmp_path / "test11.txt",
            tmp_path / "test" / "test12.txt",
        ]

        with patch(
            f"{deadline.__package__}.job_attachments.download._get_asset_root_from_metadata",
            return_value="/test_root",
        ):
            output_downloader = OutputDownloader(
                s3_settings=self.job_attachment_settings,
                farm_id=farm_id,
                queue_id=queue_id,
                job_id="job-1",
                step_id=None,
                task_id=None,
            )

        output_downloader.set_root_path("/test_root", str(tmp_path.resolve()))
        output_downloader.download()
        assert set(expected_files) == set(
            [path for path in tmp_path.glob("**/*") if path.is_file()]
        )

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="This test is for paths in POSIX path format and will be skipped on Windows.",
    )
    @pytest.mark.parametrize(
        "outputs_by_root",
        [
            {
                "/local/home": ManifestPathGroup(
                    total_bytes=1,
                    files_by_hash_alg={
                        HashAlgorithm.XXH128: [
                            ManifestPathv2023_03_03(
                                path="../inputs/input1.txt", hash="a", size=1, mtime=1
                            )
                        ],
                    },
                ),
            },
            {
                "/local/home": ManifestPathGroup(
                    total_bytes=1,
                    files_by_hash_alg={
                        HashAlgorithm.XXH128: [
                            ManifestPathv2023_03_03(
                                path="/inputs/input1.txt", hash="a", size=1, mtime=1
                            )
                        ],
                    },
                ),
            },
            {
                "home": ManifestPathGroup(
                    total_bytes=1,
                    files_by_hash_alg={
                        HashAlgorithm.XXH128: [
                            ManifestPathv2023_03_03(
                                path="/inputs/input1.txt", hash="a", size=1, mtime=1
                            )
                        ],
                    },
                ),
            },
            {
                "/local/home": ManifestPathGroup(
                    total_bytes=1,
                    files_by_hash_alg={
                        HashAlgorithm.XXH128: [
                            ManifestPathv2023_03_03(path="////", hash="a", size=1, mtime=1)
                        ],
                    },
                ),
            },
        ],
    )
    def test_OutputDownloader_download_posix_invalid_file_path_fails(
        self, farm_id, queue_id, outputs_by_root: dict[str, ManifestPathGroup]
    ):
        self.create_output_downloaded_and_validate_path(farm_id, outputs_by_root, queue_id)

    def create_output_downloaded_and_validate_path(self, farm_id, outputs_by_root, queue_id):
        with patch(
            f"{deadline.__package__}.job_attachments.download.get_job_output_paths_by_asset_root",
            return_value=outputs_by_root,
        ):
            output_downloader = OutputDownloader(
                s3_settings=self.job_attachment_settings,
                farm_id=farm_id,
                queue_id=queue_id,
                job_id="job-1",
                step_id=None,
                task_id=None,
            )
        with (
            patch(
                f"{deadline.__package__}.job_attachments.download.download_files", return_value=[]
            ),
            pytest.raises((PathOutsideDirectoryError, ValueError)),
        ):
            output_downloader.download()

    @pytest.mark.skipif(
        sys.platform != "win32",
        reason="This test is for paths in Windows path format and will be skipped on non-Windows.",
    )
    @pytest.mark.parametrize(
        "outputs_by_root",
        [
            {
                "C:/Users": ManifestPathGroup(
                    total_bytes=1,
                    files_by_hash_alg={
                        HashAlgorithm.XXH128: [
                            ManifestPathv2023_03_03(
                                path="../inputs/input1.txt", hash="a", size=1, mtime=1
                            )
                        ],
                    },
                ),
            },
            {
                "C:/Users": ManifestPathGroup(
                    total_bytes=1,
                    files_by_hash_alg={
                        HashAlgorithm.XXH128: [
                            ManifestPathv2023_03_03(
                                path="C:/inputs/input1.txt", hash="a", size=1, mtime=1
                            )
                        ],
                    },
                ),
            },
            {
                "/C:": ManifestPathGroup(
                    total_bytes=1,
                    files_by_hash_alg={
                        HashAlgorithm.XXH128: [
                            ManifestPathv2023_03_03(
                                path="inputs/input1.txt", hash="a", size=1, mtime=1
                            )
                        ],
                    },
                ),
            },
            {
                "C:/Users": ManifestPathGroup(
                    total_bytes=1,
                    files_by_hash_alg={
                        HashAlgorithm.XXH128: [
                            ManifestPathv2023_03_03(path="////", hash="a", size=1, mtime=1)
                        ],
                    },
                ),
            },
        ],
    )
    def test_OutputDownloader_download_windows_invalid_file_path_fails(
        self, farm_id, queue_id, outputs_by_root: dict[str, ManifestPathGroup]
    ):
        self.create_output_downloaded_and_validate_path(farm_id, outputs_by_root, queue_id)

    def test_get_asset_root_from_metadata_returns_none_if_not_found(self):
        assert _get_asset_root_from_metadata(metadata={}) is None

    def test_get_manifest_from_s3_error_message_on_access_denied(self):
        """
        Test if the function raises the expected exception with a proper error message
        when S3 client's download_fileobj returns an Access Denied (403) error.
        """
        s3_client = boto3.client("s3")
        stubber = Stubber(s3_client)
        stubber.add_client_error(
            "get_object",
            service_error_code="AccessDenied",
            service_message="Access Denied",
            http_status_code=403,
        )

        with (
            stubber,
            patch(
                f"{deadline.__package__}.job_attachments.download.get_s3_client",
                return_value=s3_client,
            ),
        ):
            with pytest.raises(JobAttachmentsS3ClientError) as exc:
                get_manifest_from_s3("test-key", "test-bucket")
            assert isinstance(exc.value.__cause__, ClientError)
            assert (
                exc.value.__cause__.response["ResponseMetadata"]["HTTPStatusCode"] == 403
                # type: ignore[attr-defined]
            )
            assert (
                "Error downloading binary file in bucket 'test-bucket', Target key or prefix: 'test-key', "
                "HTTP Status Code: 403, Forbidden or Access denied. "
            ) in str(exc.value)

    def test_get_manifest_from_s3_error_message_on_timeout(self):
        """
        Test that the appropriate error is raised when a ReadTimeoutError occurs
        during an S3 client's download_fileobj call.
        """
        mock_s3_client = MagicMock()
        mock_s3_client.get_object.side_effect = ReadTimeoutError(endpoint_url="test_url")

        with patch(
            f"{deadline.__package__}.job_attachments.download.get_s3_client",
            return_value=mock_s3_client,
        ):
            with pytest.raises(AssetSyncError) as exc:
                get_manifest_from_s3("test-key", "test-bucket")
            assert isinstance(exc.value.__cause__, BotoCoreError)
            assert (
                "An issue occurred with AWS service request while downloading binary file: "
                'Read timeout on endpoint URL: "test_url"\n'
                "This could be due to temporary issues with AWS, internet connection, or your AWS credentials. "
                "Please verify your credentials and network connection. If the problem persists, try again later"
                " or contact support for further assistance."
            ) in str(exc.value)

    def test_get_tasks_manifests_keys_from_s3_error_message_on_access_denied(self):
        """
        Test if the function raises the expected exception with a proper error message
        when S3 client's list_objects_v2 returns an Access Denied (403) error.
        """
        s3_client = boto3.client("s3")
        stubber = Stubber(s3_client)
        stubber.add_client_error(
            "list_objects_v2",
            service_error_code="AccessDenied",
            service_message="Access Denied",
            http_status_code=403,
        )

        with (
            stubber,
            patch(
                f"{deadline.__package__}.job_attachments.download.get_s3_client",
                return_value=s3_client,
            ),
        ):
            with pytest.raises(JobAttachmentsS3ClientError) as exc:
                _get_tasks_manifests_keys_from_s3(
                    "assetRoot",
                    "test-bucket",
                )
            assert isinstance(exc.value.__cause__, ClientError)
            assert (
                exc.value.__cause__.response["ResponseMetadata"]["HTTPStatusCode"] == 403
                # type: ignore[attr-defined]
            )
            assert (
                "Error listing bucket contents in bucket 'test-bucket', Target key or prefix: 'assetRoot', "
                "HTTP Status Code: 403, Forbidden or Access denied. "
            ) in str(exc.value)

    def test_get_tasks_manifests_keys_from_s3_error_message_on_timeout(self):
        """
        Test that the appropriate error is raised when S3 client's get_paginator call triggers
        a ReadTimeoutError while getting the keys of task output manifests from S3.
        """
        mock_s3_client = MagicMock()
        mock_s3_client.get_paginator.side_effect = ReadTimeoutError(endpoint_url="test_url")

        with patch(
            f"{deadline.__package__}.job_attachments.download.get_s3_client",
            return_value=mock_s3_client,
        ):
            with pytest.raises(AssetSyncError) as exc:
                _get_tasks_manifests_keys_from_s3(
                    "assetRoot",
                    "test-bucket",
                )
            assert isinstance(exc.value.__cause__, BotoCoreError)
            assert (
                "An issue occurred with AWS service request while listing bucket contents: "
                'Read timeout on endpoint URL: "test_url"\n'
                "This could be due to temporary issues with AWS, internet connection, or your AWS credentials. "
                "Please verify your credentials and network connection. If the problem persists, try again later"
                " or contact support for further assistance."
            ) in str(exc.value)

    def test_download_file_error_message_on_access_denied(self):
        """
        Test if the function raises the expected exception with a proper error message
        when S3 client's download_file returns an Access Denied (403) error.
        """
        s3_client = boto3.client("s3")
        stubber = Stubber(s3_client)
        stubber.add_client_error(
            "head_object",
            service_error_code="AccessDenied",
            service_message="Access Denied",
            http_status_code=403,
        )

        mock_lock = MagicMock()
        mock_collision_dict = MagicMock()

        file_path = ManifestPathv2023_03_03(
            path="inputs/input1.txt", hash="input1", size=1, mtime=1234000000
        )

        with (
            stubber,
            patch(
                f"{deadline.__package__}.job_attachments.download.get_s3_client",
                return_value=s3_client,
            ),
            patch(f"{deadline.__package__}.job_attachments.download.Path.mkdir"),
        ):
            with pytest.raises(JobAttachmentsS3ClientError) as exc:
                download_file(
                    file_path,
                    HashAlgorithm.XXH128,
                    "/home/username/assets",
                    mock_lock,
                    mock_collision_dict,
                    "test-bucket",
                    "rootPrefix/Data",
                    s3_client,
                )
            assert isinstance(exc.value.__cause__, ClientError)
            assert (
                exc.value.__cause__.response["ResponseMetadata"]["HTTPStatusCode"] == 403
                # type: ignore[attr-defined]
            )
            assert (
                "Error downloading file in bucket 'test-bucket', Target key or prefix: 'rootPrefix/Data/input1.xxh128', "
                "HTTP Status Code: 403, Forbidden or Access denied. "
            ) in str(exc.value)
            failed_file_path = Path("/home/username/assets/inputs/input1.txt")
            assert (f"(Failed to download the file to {str(failed_file_path)})") in str(exc.value)
            mock_lock.assert_not_called()
            mock_collision_dict.assert_not_called()

    def test_download_file_error_message_on_timeout(self):
        """
        Test that the appropriate error is raised when a ReadTimeoutError occurs
        during a transfer manager's download operation.
        """
        mock_s3_client = MagicMock()
        mock_future = MagicMock()
        mock_transfer_manager = MagicMock()
        mock_transfer_manager.download.return_value = mock_future
        mock_future.result.side_effect = ReadTimeoutError(endpoint_url="test_url")
        mock_lock = MagicMock()
        mock_collision_dict = MagicMock()

        file_path = ManifestPathv2023_03_03(
            path="inputs/input1.txt", hash="input1", size=1, mtime=1234000000
        )

        with (
            patch(
                f"{deadline.__package__}.job_attachments.download.get_s3_client",
                return_value=mock_s3_client,
            ),
            patch(
                f"{deadline.__package__}.job_attachments.download.get_s3_transfer_manager",
                return_value=mock_transfer_manager,
            ),
            patch(f"{deadline.__package__}.job_attachments.download.Path.mkdir"),
        ):
            with pytest.raises(AssetSyncError) as exc:
                download_file(
                    file_path,
                    HashAlgorithm.XXH128,
                    "/home/username/assets",
                    mock_lock,
                    mock_collision_dict,
                    "test-bucket",
                    "rootPrefix/Data",
                    mock_s3_client,
                )
            assert isinstance(exc.value.__cause__, BotoCoreError)
            assert (
                "An issue occurred with AWS service request while downloading file: "
                'Read timeout on endpoint URL: "test_url"\n'
                "This could be due to temporary issues with AWS, internet connection, or your AWS credentials. "
                "Please verify your credentials and network connection. If the problem persists, try again later"
                " or contact support for further assistance."
            ) in str(exc.value)
            mock_lock.assert_not_called()
            mock_collision_dict.assert_not_called()

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="This test is for Linux path only.",
    )
    def test_windows_long_path_exception_PosixOS(self):
        mock_s3_client = MagicMock()
        mock_future = MagicMock()
        mock_transfer_manager = MagicMock()
        mock_transfer_manager.download.return_value = mock_future
        mock_future.result.side_effect = Exception("Test exception")
        mock_lock = MagicMock()
        mock_collision_dict = MagicMock()

        file_path = ManifestPathv2023_03_03(
            path="very/long/input/to/test/windows/max/file/path/for/error/handling/when/downloading/assest/from/job/attachment.txt",
            hash="path",
            size=1,
            mtime=1234000000,
        )

        local_path = "Users/path/to/a/very/long/file/path/that/exceeds/the/windows/max/path/length/for/testing/max/file/path/error/handling/when/download/or/syncing/assest/using/job/attachment"

        self.download_file_and_check_exception(
            file_path,
            local_path,
            mock_collision_dict,
            mock_lock,
            mock_s3_client,
            mock_transfer_manager,
        )

    def download_file_and_check_exception(
        self,
        file_path,
        local_path,
        mock_collision_dict,
        mock_lock,
        mock_s3_client,
        mock_transfer_manager,
    ):
        with (
            patch(
                f"{deadline.__package__}.job_attachments.download.get_s3_client",
                return_value=mock_s3_client,
            ),
            patch(
                f"{deadline.__package__}.job_attachments.download.get_s3_transfer_manager",
                return_value=mock_transfer_manager,
            ),
            patch(f"{deadline.__package__}.job_attachments.download.Path.mkdir"),
        ):
            with pytest.raises(AssetSyncError) as exc:
                download_file(
                    file_path,
                    HashAlgorithm.XXH128,
                    local_path,
                    mock_lock,
                    mock_collision_dict,
                    "test-bucket",
                    "rootPrefix/Data",
                    mock_s3_client,
                )
        expected_message = "Test exception"
        assert str(exc.value) == expected_message
        mock_lock.assert_not_called()
        mock_collision_dict.assert_not_called()

    @pytest.mark.skipif(
        sys.platform != "win32",
        reason="This test is for Windows path only.",
    )
    def test_windows_long_path(self):
        mock_s3_client = MagicMock()
        mock_future = MagicMock()
        mock_transfer_manager = MagicMock()
        mock_transfer_manager.download.return_value = mock_future
        mock_future.result.side_effect = Exception("Test exception")
        mock_lock = MagicMock()
        mock_collision_dict = MagicMock()

        file_path = ManifestPathv2023_03_03(
            path="very/long/input/to/test/windows/max/file/path/for/error/handling/when/downloading/assest/from/job/attachment.txt",
            hash="path",
            size=1,
            mtime=1234000000,
        )

        local_path = "C:\\path\\to\\a\\very\\long\\file\\path\\that\\exceeds\\the\\windows\\max\\path\\length\\for\\testing\\max\\file\\path\\error\\handling\\when\\download\\or\\syncing\\assest\\using\\job\\attachment"

        self.download_file_and_check_exception(
            file_path,
            local_path,
            mock_collision_dict,
            mock_lock,
            mock_s3_client,
            mock_transfer_manager,
        )

    @pytest.mark.skipif(
        sys.platform != "win32",
        reason="This test is for Windows path only.",
    )
    def test_windows_long_path_UNC_notation_WindowsOS(self):
        """
        download_file applies the \\\\?\\ prefix to a long destination it is handed plain.

        Not parametrized over the registry setting, and no patch of
        _is_windows_long_path_registry_enabled: that helper has no production callers, so
        patching it could not change this code path either way. Registry-result
        independence is covered directly in test_utils.py. The fixture supplies an
        unprefixed destination so the conversion actually happens here rather than being
        pre-applied by the caller.
        """
        (
            file_path,
            local_path,
            mock_collision_dict,
            mock_lock,
            mock_s3_client,
            mock_transfer_manager,
        ) = self.setup_mocks_and_file_path()

        assert not local_path.startswith(WINDOWS_UNC_PATH_STRING_PREFIX), (
            "The destination must start out plain, otherwise this test asserts nothing "
            "about the prefix being applied."
        )

        with (
            patch(
                f"{deadline.__package__}.job_attachments.download.get_s3_client",
                return_value=mock_s3_client,
            ),
            patch(
                f"{deadline.__package__}.job_attachments.download.get_s3_transfer_manager",
                return_value=mock_transfer_manager,
            ),
            patch(f"{deadline.__package__}.job_attachments.download.Path.mkdir"),
        ):
            with pytest.raises(AssetSyncError) as exc:
                download_file(
                    file_path,
                    HashAlgorithm.XXH128,
                    local_path,
                    mock_lock,
                    mock_collision_dict,
                    "test-bucket",
                    "rootPrefix/Data",
                    mock_s3_client,
                )
        expected_message = "Test exception"
        assert str(exc.value) == expected_message
        mock_lock.assert_not_called()
        mock_collision_dict.assert_not_called()

        # The plain destination came back prefixed exactly once, and the prefix was
        # applied to the path the transfer manager actually writes to.
        fileobj = mock_transfer_manager.download.call_args.kwargs["fileobj"]
        assert fileobj.startswith(WINDOWS_UNC_PATH_STRING_PREFIX)
        assert not fileobj.startswith(WINDOWS_UNC_PATH_STRING_PREFIX * 2)
        assert fileobj.endswith("attachment.txt")

    def setup_mocks_and_file_path(self):
        mock_s3_client = MagicMock()
        mock_future = MagicMock()
        mock_transfer_manager = MagicMock()
        mock_transfer_manager.download.return_value = mock_future
        mock_future.result.side_effect = Exception("Test exception")
        mock_lock = MagicMock()
        mock_collision_dict = MagicMock()
        file_path = ManifestPathv2023_03_03(
            path="very/long/input/to/test/windows/max/file/path/for/error/handling/when/downloading/assest/from/job/attachment.txt",
            hash="path",
            size=1,
            mtime=1234000000,
        )
        # Deliberately unprefixed: download_file is responsible for applying the prefix,
        # so a pre-prefixed destination would bypass the conversion under test.
        local_path = "C:\\path\\to\\a\\very\\long\\file\\path\\that\\exceeds\\the\\windows\\max\\path\\length\\for\\testing\\max\\file\\path\\error\\handling\\when\\download\\or\\syncing\\assest\\using\\job\\attachment"
        # download_file prefixes local_download_dir joined with the manifest's relative
        # path, not the directory alone, so the length check has to measure the join --
        # local_path on its own is only 167 chars and would not require the prefix.
        destination = str(Path(local_path).joinpath(file_path.path))
        assert len(destination) + TEMP_DOWNLOAD_ADDED_CHARS_LENGTH >= WINDOWS_MAX_PATH_LENGTH, (
            f"The destination must be long enough to require the prefix, got {len(destination)}"
        )
        return (
            file_path,
            local_path,
            mock_collision_dict,
            mock_lock,
            mock_s3_client,
            mock_transfer_manager,
        )

    def _test_create_copy_long_path_scenario(
        self, base_dir, long_base_name, expect_unc_prefix=False
    ):
        """
        Common test logic for CREATE_COPY long path scenarios.
        Tests that original path is not long but copy becomes long.
        """
        original_file = Path(base_dir) / f"{long_base_name}.txt"
        copy_file = Path(base_dir) / f"{long_base_name} (1).txt"

        # Verify our test scenario is correct
        original_len = len(str(original_file)) + TEMP_DOWNLOAD_ADDED_CHARS_LENGTH
        copy_len = len(str(copy_file)) + TEMP_DOWNLOAD_ADDED_CHARS_LENGTH
        assert original_len < WINDOWS_MAX_PATH_LENGTH, (
            f"Original should NOT be long path: {original_len}"
        )
        assert copy_len >= WINDOWS_MAX_PATH_LENGTH, f"Copy should become long path: {copy_len}"

        # Create test file path object for the manifest
        file_path = ManifestPathv2023_03_03(
            path=f"{long_base_name}.txt", hash="testhash", size=1, mtime=1234000000
        )

        # Mock S3 operations to simulate successful download
        mock_s3_client = MagicMock()
        mock_future = MagicMock()
        mock_transfer_manager = MagicMock()
        mock_transfer_manager.download.return_value = mock_future
        mock_future.result.return_value = None

        mock_lock = MagicMock()
        mock_collision_dict: DefaultDict[str, int] = DefaultDict(int)

        with (
            patch(
                f"{deadline.__package__}.job_attachments.download.get_s3_client",
                return_value=mock_s3_client,
            ),
            patch(
                f"{deadline.__package__}.job_attachments.download.get_s3_transfer_manager",
                return_value=mock_transfer_manager,
            ),
            patch(
                f"{deadline.__package__}.job_attachments._utils._is_windows_long_path_registry_enabled",
                return_value=False,  # Ensure UNC prefix is used for Windows
            ),
            patch(
                "pathlib.Path.is_file",
                return_value=True,  # Simulate that original file exists to force conflict
            ),
            patch(
                f"{deadline.__package__}.job_attachments.download._get_new_copy_file_path",
                return_value=copy_file,
            ),
            patch("pathlib.Path.mkdir"),
            patch("os.utime"),
        ):
            # Call download_file with CREATE_COPY resolution
            download_file(
                file_path,
                HashAlgorithm.XXH128,
                str(base_dir),
                mock_lock,
                mock_collision_dict,
                "test-bucket",
                "rootPrefix/Data",
                mock_s3_client,
                file_conflict_resolution=FileConflictResolution.CREATE_COPY,
            )

            # Verify the download was called
            download_calls = mock_transfer_manager.download.call_args_list
            assert len(download_calls) == 1, "Should have made exactly one download call"

            download_call = download_calls[0]
            # Get fileobj from positional args or kwargs
            if len(download_call.args) >= 3:
                fileobj_path = download_call.args[2]
            else:
                fileobj_path = download_call.kwargs.get("fileobj", "")

            # Platform-specific path format validation
            if expect_unc_prefix:
                # Windows: verify UNC prefix is used
                assert fileobj_path.startswith("\\\\?\\"), (
                    f"Copy file path should use UNC prefix for long paths, got: {fileobj_path}"
                )

                # Verify the underlying path length that triggered the conversion
                underlying_path = fileobj_path.replace("\\\\?\\", "")
                assert (
                    len(underlying_path) + TEMP_DOWNLOAD_ADDED_CHARS_LENGTH
                    >= WINDOWS_MAX_PATH_LENGTH
                ), (
                    f"The underlying path + temp chars should be at/over Windows limit: {len(underlying_path) + 9}"
                )
            else:
                # POSIX: verify no UNC prefix is used
                assert not fileobj_path.startswith("\\\\?\\"), (
                    f"POSIX systems should not use UNC prefix, got: {fileobj_path}"
                )

                # Verify the path is the expected copy path
                expected_copy_path = str(copy_file)
                assert fileobj_path == expected_copy_path, (
                    f"Should use normal path format on POSIX: expected {expected_copy_path}, got {fileobj_path}"
                )

            # Verify it contains the copy filename pattern
            assert f"{long_base_name} (1).txt" in fileobj_path, (
                "Should contain the copy filename pattern"
            )

    @pytest.mark.skipif(
        sys.platform != "win32",
        reason="This test is for Windows long path handling only.",
    )
    def test_download_file_create_copy_becomes_long_path_windows(self):
        """
        Test that when CREATE_COPY conflict resolution creates a filename that becomes a Windows long path,
        download_file converts it to use the UNC prefix (\\?\\) format and successfully downloads the file.
        """
        # Create a path that's just under the Windows limit, but becomes long with " (1)"
        base_dir = "C:\\" + "a" * 100  # Directory part
        long_base_name = "b" * 141  # Filename part - calculated to hit threshold

        # Use the common test logic with Windows-specific validation
        self._test_create_copy_long_path_scenario(base_dir, long_base_name, expect_unc_prefix=True)

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="This test is for POSIX systems.",
    )
    @pytest.mark.parametrize(
        "dir_multiplier,filename_len",
        [
            (14, 85) if sys.platform == "darwin" else (22, 72),
        ],
    )
    def test_download_file_create_copy_long_path_posix(self, dir_multiplier, filename_len):
        """
        Test that CREATE_COPY conflict resolution works correctly on POSIX systems
        with long filenames and actually downloads the file.

        The variables have been decided such that they cross the max path length of 260
        They are different for MacOS and Linux because of different temp directory lengths
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            nested_dir = tmp_path / ("longdir" * dir_multiplier)
            long_base_name = "a" * filename_len

            # Use the common test logic with POSIX-specific validation
            self._test_create_copy_long_path_scenario(
                nested_dir, long_base_name, expect_unc_prefix=False
            )


@pytest.mark.parametrize("manifest_version", [ManifestVersion.v2023_03_03])
class TestFullDownloadPrefixesWithSlashes:
    """
    Tests for downloads from cas when the queue prefixes are created.
    """

    @pytest.fixture(autouse=True)
    def before_test(
        self,
        request,
        create_s3_bucket: Callable[[str], None],
        farm_id: str,
        queue_id: str,
        default_queue: Queue,
        create_get_queue_response: Callable[[Queue], dict[str, Any]],
        manifest_version: ManifestVersion,
    ):
        """
        Setup the default queue and s3 bucket for all asset tests.
        Mark test with `no_setup` if you don't want this setup to run.
        """
        if "no_setup" in request.keywords:
            return

        self.queue = default_queue
        assert self.queue.jobAttachmentSettings
        self.queue.jobAttachmentSettings.rootPrefix = "test////////"
        self.queue_response = create_get_queue_response(self.queue)
        create_s3_bucket(self.queue.jobAttachmentSettings.s3BucketName)

        s3 = boto3.Session(region_name="us-west-2").resource("s3")  # pylint: disable=invalid-name
        bucket = s3.Bucket(self.queue.jobAttachmentSettings.s3BucketName)

        for i in range(1, 15):
            bucket.upload_fileobj(
                BytesIO(b"a"),
                f"{self.queue.jobAttachmentSettings.rootPrefix}/Data/test{i}.xxh128",
            )

        for manifest in MANIFEST_VERSION_TO_MANIFESTS[manifest_version]:
            bucket.upload_fileobj(
                BytesIO(manifest.manifests),
                f"{self.queue.jobAttachmentSettings.rootPrefix}/"
                f"Manifests/{farm_id}/{queue_id}/{manifest.prefix}",
            )

        # Put random junk in the outputs prefix to make sure it isn't downloaded.
        bucket.upload_fileobj(
            BytesIO(b"a"),
            f"{self.queue.jobAttachmentSettings.rootPrefix}/"
            f"Manifests/{farm_id}/{queue_id}/job-1/step-1/task-1-1/junk",
        )

        bucket.upload_fileobj(
            BytesIO(b"a"),
            f"{self.queue.jobAttachmentSettings.rootPrefix}/"
            f"Manifests/{farm_id}/{queue_id}/job-1/step-1/junk.json",
        )

        bucket.upload_fileobj(
            BytesIO(b"a"),
            f"{self.queue.jobAttachmentSettings.rootPrefix}/"
            f"Manifests/{farm_id}/{queue_id}/job-1/junk2.json",
        )

    def test_download_task_output_prefixes_with_slashes(
        self, farm_id, queue_id, tmp_path: Path, manifest_version: ManifestVersion
    ):
        assert self.queue.jobAttachmentSettings
        assert_download_task_output(
            self.queue.jobAttachmentSettings,
            farm_id,
            queue_id,
            tmp_path,
            expected_files={
                str(tmp_path): [
                    tmp_path / "test1.txt",
                    tmp_path / "test" / "test2.txt",
                    tmp_path / "test" / "test3.txt",
                    tmp_path / "test4.txt",
                ]
            },
            expected_total_bytes=4,
            manifest_version=manifest_version,
        )

    def test_download_step_prefixes_with_slashes(
        self, farm_id, queue_id, tmp_path: Path, manifest_version: ManifestVersion
    ):
        assert self.queue.jobAttachmentSettings
        assert_download_step_output(
            self.queue.jobAttachmentSettings,
            farm_id,
            queue_id,
            tmp_path,
            expected_files={
                str(tmp_path): [
                    tmp_path / "test1.txt",
                    tmp_path / "test" / "test2.txt",
                    tmp_path / "test" / "test3.txt",
                    tmp_path / "test4.txt",
                    tmp_path / "test13.txt",
                    tmp_path / "test" / "test14.txt",
                    tmp_path / "test5.txt",
                    tmp_path / "test" / "test6.txt",
                ]
            },
            expected_total_bytes=8,
            manifest_version=manifest_version,
        )

    def test_download_job_prefixes_with_slashes(
        self, farm_id, queue_id, tmp_path: Path, manifest_version: ManifestVersion
    ):
        assert self.queue.jobAttachmentSettings
        assert_download_output(
            self.queue.jobAttachmentSettings,
            farm_id,
            queue_id,
            tmp_path,
            expected_files={
                str(tmp_path): [
                    tmp_path / "test1.txt",
                    tmp_path / "test" / "test2.txt",
                    tmp_path / "test" / "test3.txt",
                    tmp_path / "test4.txt",
                    tmp_path / "test13.txt",
                    tmp_path / "test" / "test14.txt",
                    tmp_path / "test5.txt",
                    tmp_path / "test" / "test6.txt",
                    tmp_path / "test7.txt",
                    tmp_path / "test" / "test8.txt",
                    tmp_path / "test" / "test9.txt",
                    tmp_path / "test10.txt",
                    tmp_path / "test11.txt",
                    tmp_path / "test" / "test12.txt",
                ]
            },
            expected_total_bytes=14,
            manifest_version=manifest_version,
        )


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="This test is for paths in POSIX path format and will be skipped on Windows.",
)
@pytest.mark.parametrize(
    "root_path, output_paths",
    [
        ("/local/home", ["test.png"]),
        ("/local/home", ["outputs/test.png"]),
        ("/local/home", ["../home/outputs/test.png"]),
        ("/local/home/documents/..", ["outputs/test.png"]),
        ("/local/home/documents/..", ["../home/outputs/test.png"]),
        ("/////local/home", ["test.png"]),
    ],
)
def test_ensure_paths_within_directory_posix_no_error(root_path: str, output_paths: list[str]):
    _ensure_paths_within_directory(root_path, output_paths)


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="This test is for paths in POSIX path format and will be skipped on Windows.",
)
@pytest.mark.parametrize(
    "root_path, output_paths",
    [
        ("/local/home", ["../test.png"]),
        ("/local/home", ["outputs/../../test.png"]),
        ("/local/home", ["../home/../outputs/test.png"]),
        ("/local/home", ["/outputs/test.png"]),
        ("local", ["local/outputs/test.png"]),
        ("C:/Users", ["outputs/test.png"]),
        ("", ["outputs/test.png"]),
    ],
)
def test_ensure_paths_within_directory_posix_raises_error(root_path: str, output_paths: list[str]):
    with pytest.raises((PathOutsideDirectoryError, ValueError)):
        _ensure_paths_within_directory(root_path, output_paths)


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="This test is for paths in Windows path format and will be skipped on non-Windows.",
)
@pytest.mark.parametrize(
    "root_path, output_paths",
    [
        ("C:/Users", ["test.png"]),
        ("C:/Users", ["outputs/test.png"]),
        ("C:/Users", ["../Users/outputs/test.png"]),
        ("C:/Users/Temp/..", ["outputs/test.png"]),
        ("C:/Users/Temp/..", ["../Users/outputs/test.png"]),
    ],
)
def test_ensure_paths_within_directory_windows_no_error(root_path: str, output_paths: list[str]):
    _ensure_paths_within_directory(root_path, output_paths)


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="This test is for paths in Windows path format and will be skipped on non-Windows.",
)
@pytest.mark.parametrize(
    "root_path, output_paths",
    [
        ("C:/Users", ["../test.png"]),
        ("C:/Users", ["test.png", "../test.png"]),
        ("C:/Users", ["outputs/../../test.png"]),
        ("C:/Users", ["../home/../outputs/test.png"]),
        ("C:/Users", ["C:/Temp/outputs/test.png"]),
        (":/Users", ["outputs/test.png"]),
        ("/Users", ["outputs/test.png"]),
        ("/local/home", ["outputs/test.png"]),
        ("", ["outputs/test.png"]),
    ],
)
def test_ensure_paths_within_directory_windows_raises_error(
    root_path: str, output_paths: list[str]
):
    with pytest.raises((PathOutsideDirectoryError, ValueError)):
        _ensure_paths_within_directory(root_path, output_paths)


def test_merge_asset_manifests(
    test_manifest_one: dict, test_manifest_two: dict, merged_manifest: dict
):
    """
    Test that merging two manifests correctly overlays the 2nd on top of the 1st
    """
    manifests = [
        decode_manifest(json.dumps(test_manifest_one)),
        decode_manifest(json.dumps(test_manifest_two)),
    ]

    actual_merged_manifest = merge_asset_manifests(manifests)

    assert decode_manifest(json.dumps(merged_manifest)) == actual_merged_manifest


def test_merge_asset_manifests_empty():
    """
    Test that merging an empty list returns None
    """
    assert merge_asset_manifests([]) is None


def test_merge_asset_manifest_single(test_manifest_one: dict):
    """
    Test that merging a single manifest returns the same manifest
    """
    manifest = decode_manifest(json.dumps(test_manifest_one))
    actual_merged_manifest = merge_asset_manifests([manifest])

    assert actual_merged_manifest == manifest


def on_downloading_files(progress: ProgressReportMetadata) -> bool:
    return True


def test_download_files_from_manifests(
    test_manifest_one: dict,
    test_manifest_two: dict,
):
    manifests: list[BaseAssetManifest] = [
        decode_manifest(json.dumps(test_manifest_one)),
        decode_manifest(json.dumps(test_manifest_two)),
    ]

    merged_manifest = merge_asset_manifests(manifests)

    assert merged_manifest

    downloaded_files: list[str] = []

    def download_file(*args):
        nonlocal downloaded_files
        downloaded_files.append(args[0].path)
        return (40, Path(args[0].path))

    with (
        patch(
            f"{deadline.__package__}.job_attachments.download.download_file",
            side_effect=download_file,
        ),
        patch(f"{deadline.__package__}.job_attachments.download.get_s3_client"),
    ):
        download_files_from_manifests(
            s3_bucket="s3_settings.s3BucketName",
            manifests_by_root={"/test": merged_manifest},
            cas_prefix="s3_settings.full_cas_prefix()",
            session=boto3.Session(region_name="us-west-2"),
            on_downloading_files=on_downloading_files,
        )

    assert sorted(downloaded_files) == ["a.txt", "b.txt", "c.txt", "d.txt"]


def test_handle_existing_vfs_no_mount_returns(test_manifest_one: dict):
    """
    Test that handling an existing manifest for a non existent mount returns the manifest
    """
    manifest = decode_manifest(json.dumps(test_manifest_one))
    with patch(
        f"{deadline.__package__}.job_attachments.download.VFSProcessManager.is_mount",
        return_value=False,
    ) as mock_is_mount:
        result_manifest = handle_existing_vfs(
            manifest, Path("/some/session/dir"), "/not/a/mount", "test-user"
        )
        mock_is_mount.assert_called_once_with("/not/a/mount")
    assert manifest == result_manifest


def test_handle_existing_vfs_success(
    test_manifest_one: dict, test_manifest_two: dict, merged_manifest: dict
):
    """
    Test that handling an existing manifest for a mount which exists attempts to merge the manifests and
    shut down the mount
    """
    manifest_one = decode_manifest(json.dumps(test_manifest_one))
    manifest_two = decode_manifest(json.dumps(test_manifest_two))
    merged_decoded = decode_manifest(json.dumps(merged_manifest))
    session_path = Path("/some/session/dir")
    with (
        patch(
            f"{deadline.__package__}.job_attachments.download.VFSProcessManager.is_mount",
            return_value=True,
        ) as mock_is_mount,
        patch(
            f"{deadline.__package__}.job_attachments.download.VFSProcessManager.get_manifest_path_for_mount",
            return_value="/some/manifest/path",
        ) as mock_get_manifest_path,
        patch(
            f"{deadline.__package__}.job_attachments.download._read_manifest_file",
            return_value=manifest_one,
        ) as mock_decode_manifest,
        patch(
            f"{deadline.__package__}.job_attachments.download.VFSProcessManager.kill_process_at_mount",
        ) as mock_kill_process,
    ):
        result_manifest = handle_existing_vfs(
            manifest_two, session_path, "/some/mount", "test-user"
        )
        mock_is_mount.assert_called_once_with("/some/mount")
        mock_get_manifest_path.assert_called_once_with(
            session_dir=session_path, mount_point="/some/mount"
        )
        mock_decode_manifest.assert_called_once_with("/some/manifest/path")
        mock_kill_process.assert_called_once_with(
            session_dir=session_path, mount_point="/some/mount", os_user="test-user"
        )
    assert result_manifest == merged_decoded


def _get_current_posix_group() -> tuple[str, int]:
    """Return the current POSIX group without importing grp during Windows test collection."""
    import grp

    effective_gid: int = os.getegid()  # type: ignore[attr-defined]
    group_name: str = grp.getgrgid(effective_gid).gr_name  # type: ignore[attr-defined]
    return group_name, effective_gid


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX descriptor test")
@pytest.mark.parametrize(
    "support_directory",
    [
        VFS_CACHE_REL_PATH_IN_SESSION,
        VFS_MANIFEST_FOLDER_IN_SESSION,
        VFS_LOGS_FOLDER_IN_SESSION,
    ],
)
def test_mount_vfs_from_manifests_rejects_support_directory_symlink(
    tmp_path: Path, support_directory: str
):
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_dir.chmod(0o750)
    original_mode = stat.S_IMODE(outside_dir.stat().st_mode)
    (session_dir / support_directory).symlink_to(outside_dir, target_is_directory=True)

    os_group, _ = _get_current_posix_group()
    fs_permissions = PosixFileSystemPermissionSettings("test-user", os_group, 0o20, 0o20)

    with pytest.raises(OSError):
        mount_vfs_from_manifests(
            "test-bucket",
            {},
            boto3_session=boto3.Session(region_name="us-west-2"),
            session_dir=session_dir,
            os_env_vars={},
            fs_permission_settings=fs_permissions,
            cas_prefix="cas/test",
        )

    assert stat.S_IMODE(outside_dir.stat().st_mode) == original_mode
    assert not (outside_dir / "cas").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX descriptor test")
def test_create_posix_directory_tree_uses_leaf_and_parent_modes(tmp_path: Path):
    session_dir = tmp_path / "session"
    cache_dir = session_dir / VFS_CACHE_REL_PATH_IN_SESSION
    prefix_dir = cache_dir / "DeadlineCloud"
    leaf_dir = prefix_dir / "Data"
    leaf_dir.mkdir(parents=True)
    for directory in (cache_dir, prefix_dir, leaf_dir):
        directory.chmod(0o700)

    os_group, effective_gid = _get_current_posix_group()
    _create_posix_directory_tree(
        root=session_dir,
        relative_path=Path(VFS_CACHE_REL_PATH_IN_SESSION) / "DeadlineCloud" / "Data",
        os_group=os_group,
        leaf_mode=0o040,
        parent_mode=0o020,
    )

    assert stat.S_IMODE(cache_dir.stat().st_mode) == 0o720
    assert stat.S_IMODE(prefix_dir.stat().st_mode) == 0o720
    assert stat.S_IMODE(leaf_dir.stat().st_mode) == 0o740
    assert all(path.stat().st_gid == effective_gid for path in (cache_dir, prefix_dir, leaf_dir))


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX descriptor test")
def test_create_posix_directory_tree_closes_descriptors_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    os_group, _ = _get_current_posix_group()
    opened_fds: list[int] = []
    closed_fds: list[int] = []
    real_open = os.open
    real_close = os.close

    def tracking_open(*args: Any, **kwargs: Any) -> int:
        descriptor = real_open(*args, **kwargs)
        opened_fds.append(descriptor)
        return descriptor

    def tracking_close(descriptor: int) -> None:
        closed_fds.append(descriptor)
        real_close(descriptor)

    def fail_fchown(*args: Any, **kwargs: Any) -> None:
        raise OSError("injected fchown failure")

    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "close", tracking_close)
    monkeypatch.setattr(os, "fchown", fail_fchown)

    with pytest.raises(OSError, match="injected fchown failure"):
        _create_posix_directory_tree(
            root=session_dir,
            relative_path=Path(VFS_CACHE_REL_PATH_IN_SESSION) / "DeadlineCloud" / "Data",
            os_group=os_group,
            leaf_mode=0o020,
            parent_mode=0o020,
        )

    assert opened_fds
    assert sorted(closed_fds) == sorted(opened_fds)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX descriptor test")
def test_create_posix_directory_tree_rejects_leaf_symlink(tmp_path: Path):
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(mode=0o750)
    original_mode = stat.S_IMODE(outside_dir.stat().st_mode)
    (session_dir / VFS_MANIFEST_FOLDER_IN_SESSION).symlink_to(outside_dir, target_is_directory=True)

    os_group, _ = _get_current_posix_group()
    with pytest.raises(OSError):
        _create_posix_directory_tree(
            root=session_dir,
            relative_path=Path(VFS_MANIFEST_FOLDER_IN_SESSION),
            os_group=os_group,
            leaf_mode=0o064,
        )

    assert stat.S_IMODE(outside_dir.stat().st_mode) == original_mode


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX descriptor test")
def test_create_posix_directory_tree_rejects_intermediate_symlink(tmp_path: Path):
    session_dir = tmp_path / "session"
    cache_dir = session_dir / VFS_CACHE_REL_PATH_IN_SESSION
    cache_dir.mkdir(parents=True)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(mode=0o750)
    original_mode = stat.S_IMODE(outside_dir.stat().st_mode)
    (cache_dir / "DeadlineCloud").symlink_to(outside_dir, target_is_directory=True)

    os_group, _ = _get_current_posix_group()
    with pytest.raises(OSError):
        _create_posix_directory_tree(
            root=session_dir,
            relative_path=Path(VFS_CACHE_REL_PATH_IN_SESSION) / "DeadlineCloud" / "Data",
            os_group=os_group,
            leaf_mode=0o020,
            parent_mode=0o020,
        )

    assert not (outside_dir / "Data").exists()
    assert stat.S_IMODE(outside_dir.stat().st_mode) == original_mode


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="This VFS test is currently not valid for windows - VFS is a linux only feature currently.",
)
def test_mount_vfs_from_manifests(
    test_manifest_one: dict, test_manifest_two: dict, merged_manifest: dict
):
    """
    Test that handling an existing manifest for a mount which exists attempts to merge the manifests and
    shut down the mount
    """
    manifest_one = decode_manifest(json.dumps(test_manifest_one))
    manifest_two = decode_manifest(json.dumps(test_manifest_two))
    merged_decoded = decode_manifest(json.dumps(merged_manifest))
    temp_dir = tempfile.TemporaryDirectory()
    temp_dir_path = Path(temp_dir.name)
    manifests_by_root = {"/some/root/one": manifest_one, "/some/root/two": manifest_two}

    os_group, _ = _get_current_posix_group()
    fs_permissions = PosixFileSystemPermissionSettings("test-user", os_group, 0o31, 0o66)

    cache_path = temp_dir_path / VFS_CACHE_REL_PATH_IN_SESSION
    manifest_path = temp_dir_path / VFS_MANIFEST_FOLDER_IN_SESSION
    logs_path = temp_dir_path / VFS_LOGS_FOLDER_IN_SESSION

    with (
        patch(
            f"{deadline.__package__}.job_attachments.download.handle_existing_vfs",
            return_value=merged_decoded,
        ) as mock_handle_existing,
        patch(
            f"{deadline.__package__}.job_attachments.download._write_manifest_to_temp_file",
        ) as mock_write_manifest,
        patch(
            f"{deadline.__package__}.job_attachments.download.VFSProcessManager.start",
        ) as mock_vfs_start,
    ):
        mount_vfs_from_manifests(
            "test-bucket",
            manifests_by_root,
            boto3_session=boto3.Session(region_name="us-west-2"),
            session_dir=temp_dir_path,
            os_env_vars={},
            fs_permission_settings=fs_permissions,
            cas_prefix="cas/test",
        )
        assert os.path.isdir(cache_path / "cas/test")
        assert os.path.isdir(manifest_path)
        assert os.path.isdir(logs_path)
        assert (
            stat.S_IMODE((cache_path / "cas").stat().st_mode) & fs_permissions.dir_mode
            == fs_permissions.dir_mode
        )
        assert (
            stat.S_IMODE((cache_path / "cas/test").stat().st_mode) & fs_permissions.file_mode
            == fs_permissions.file_mode
        )
        assert (
            stat.S_IMODE(manifest_path.stat().st_mode) & VFS_MANIFEST_FOLDER_PERMISSIONS.file_mode
            == VFS_MANIFEST_FOLDER_PERMISSIONS.file_mode
        )
        assert (
            stat.S_IMODE(logs_path.stat().st_mode) & fs_permissions.file_mode
            == fs_permissions.file_mode
        )

        mock_handle_existing.assert_has_calls(
            [
                call(
                    manifest=manifest_one,
                    session_dir=temp_dir_path,
                    mount_point="/some/root/one",
                    os_user="test-user",
                ),
                call(
                    manifest=manifest_two,
                    session_dir=temp_dir_path,
                    mount_point="/some/root/two",
                    os_user="test-user",
                ),
            ]
        )

        mock_write_manifest.assert_has_calls(
            [call(merged_decoded, dir=manifest_path), call(merged_decoded, dir=manifest_path)]
        )
        mock_vfs_start.assert_has_calls(
            [call(session_dir=temp_dir_path), call(session_dir=temp_dir_path)]
        )


class _FakeImdsResponse:
    """A minimal stand-in for the HTTP response botocore's instance metadata fetcher reads."""

    def __init__(self, status_code: int, text: str) -> None:
        self.status_code = status_code
        self.text = text
        self.content = text.encode()
        self.headers: dict[str, str] = {}


def _fake_imds_send(availability_zone: str) -> Callable[[Any, Any], Any]:
    """Return a URLLib3Session.send replacement that serves an IMDSv2 token and the given AZ."""

    def fake_send(_self: Any, request: Any) -> Any:
        if request.method == "PUT":
            return _FakeImdsResponse(200, "fake-token")
        return _FakeImdsResponse(200, availability_zone)

    return fake_send


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="This VFS test is currently not valid for windows - VFS is a linux only feature currently.",
)
class _MountVfsRegionTestBase:
    """Shared helpers for the mount_vfs_from_manifests Region tests."""

    SESSION_REGION = "us-west-2"
    BUCKET = "test-bucket"
    LOGGER = "deadline.job_attachments.download"

    def _mount(
        self,
        tmp_path: Path,
        s3_client: Any,
        manifests_by_root: dict[str, Any],
        boto3_session: boto3.Session | None = None,
    ) -> MagicMock:
        """
        Run mount_vfs_from_manifests and return the VFSProcessManager mock. When s3_client
        is None, the real get_s3_client is used with boto3_session.
        """
        os_group, _ = _get_current_posix_group()
        fs_permissions = PosixFileSystemPermissionSettings("test-user", os_group, 0o31, 0o66)
        if boto3_session is None:
            boto3_session = boto3.Session(region_name=self.SESSION_REGION)
        with (
            (
                patch.object(download, "get_s3_client", return_value=s3_client)
                if s3_client is not None
                else nullcontext()
            ),
            patch.object(
                download, "handle_existing_vfs", side_effect=lambda manifest, **_: manifest
            ),
            patch.object(download, "_write_manifest_to_temp_file", return_value="/tmp/manifest"),
            patch.object(download, "VFSProcessManager") as mock_vfs_manager,
        ):
            mount_vfs_from_manifests(
                self.BUCKET,
                manifests_by_root,
                boto3_session=boto3_session,
                session_dir=tmp_path,
                os_env_vars={},
                fs_permission_settings=fs_permissions,
                cas_prefix="cas/test",
            )
        return mock_vfs_manager

    @staticmethod
    def _regions_passed(mock_vfs_manager: MagicMock) -> list[str]:
        # region is the second positional argument of VFSProcessManager
        return [c.args[1] for c in mock_vfs_manager.call_args_list]

    def _stubbed_client(self) -> tuple[Any, Stubber]:
        client = boto3.Session(region_name=self.SESSION_REGION).client("s3")
        return client, Stubber(client)

    def _manifests(self, test_manifest_one: dict, count: int = 1) -> dict[str, Any]:
        manifest = decode_manifest(json.dumps(test_manifest_one))
        return {f"/some/root/{i}": manifest for i in range(count)}


class TestMountVfsFromManifestsBucketRegion(_MountVfsRegionTestBase):
    """
    Tests that mount_vfs_from_manifests launches the VFS with the S3 bucket's Region,
    which can differ from the boto3 session's Region (e.g. multi-Region fleets).
    """

    @pytest.fixture(autouse=True)
    def no_instance_region(self) -> Any:
        # These tests cover the HeadBucket path, which is used when instance metadata
        # gives no Region.
        with patch.object(download, "_get_instance_region", return_value=None) as mock:
            yield mock

    def test_uses_bucket_region_when_head_bucket_succeeds(
        self, tmp_path: Path, test_manifest_one: dict, caplog: pytest.LogCaptureFixture
    ) -> None:
        client, stubber = self._stubbed_client()
        stubber.add_response(
            "head_bucket",
            {"ResponseMetadata": {"HTTPHeaders": {"x-amz-bucket-region": "us-east-2"}}},
        )
        with stubber, caplog.at_level("INFO", logger="deadline.job_attachments.download"):
            mock_vfs_manager = self._mount(tmp_path, client, self._manifests(test_manifest_one))

        assert self._regions_passed(mock_vfs_manager) == ["us-east-2"]
        assert "us-east-2" in caplog.text
        assert not [r for r in caplog.records if r.levelname == "WARNING"]

    def test_uses_bucket_region_from_access_denied_error(
        self, tmp_path: Path, test_manifest_one: dict
    ) -> None:
        client, stubber = self._stubbed_client()
        # Real HeadBucket error responses have no body, so botocore uses the HTTP status
        # code string ("403") as the error code.
        stubber.add_client_error(
            "head_bucket",
            service_error_code="403",
            service_message="Forbidden",
            http_status_code=403,
            response_meta={"HTTPHeaders": {"x-amz-bucket-region": "us-east-2"}},
        )
        with stubber:
            mock_vfs_manager = self._mount(tmp_path, client, self._manifests(test_manifest_one))

        assert self._regions_passed(mock_vfs_manager) == ["us-east-2"]

    def test_falls_back_to_session_region_when_error_has_no_region_header(
        self, tmp_path: Path, test_manifest_one: dict, caplog: pytest.LogCaptureFixture
    ) -> None:
        client, stubber = self._stubbed_client()
        stubber.add_client_error(
            "head_bucket",
            service_error_code="404",
            service_message="Not Found",
            http_status_code=404,
        )
        with stubber, caplog.at_level("WARNING", logger="deadline.job_attachments.download"):
            mock_vfs_manager = self._mount(tmp_path, client, self._manifests(test_manifest_one))

        assert self._regions_passed(mock_vfs_manager) == [self.SESSION_REGION]
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert self.BUCKET in warnings[0]
        assert self.SESSION_REGION in warnings[0]
        assert "404" in warnings[0]

    def test_falls_back_to_session_region_on_botocore_error(
        self, tmp_path: Path, test_manifest_one: dict, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = MagicMock()
        client.head_bucket.side_effect = EndpointConnectionError(
            endpoint_url="https://test-bucket.s3.us-west-2.amazonaws.com"
        )
        with caplog.at_level("WARNING", logger="deadline.job_attachments.download"):
            mock_vfs_manager = self._mount(tmp_path, client, self._manifests(test_manifest_one))

        assert self._regions_passed(mock_vfs_manager) == [self.SESSION_REGION]
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert self.BUCKET in warnings[0]
        assert self.SESSION_REGION in warnings[0]
        assert "Could not connect to the endpoint URL" in warnings[0]

    def test_uses_session_region_without_warning_when_bucket_region_matches(
        self, tmp_path: Path, test_manifest_one: dict, caplog: pytest.LogCaptureFixture
    ) -> None:
        client, stubber = self._stubbed_client()
        stubber.add_response(
            "head_bucket",
            {"ResponseMetadata": {"HTTPHeaders": {"x-amz-bucket-region": self.SESSION_REGION}}},
        )
        with stubber, caplog.at_level("INFO", logger="deadline.job_attachments.download"):
            mock_vfs_manager = self._mount(tmp_path, client, self._manifests(test_manifest_one))

        assert self._regions_passed(mock_vfs_manager) == [self.SESSION_REGION]
        assert [
            r
            for r in caplog.records
            if r.name == "deadline.job_attachments.download" and r.levelname in ("WARNING", "INFO")
        ] == []

    def test_falls_back_to_session_region_when_response_has_no_region_header(
        self, tmp_path: Path, test_manifest_one: dict, caplog: pytest.LogCaptureFixture
    ) -> None:
        client, stubber = self._stubbed_client()
        stubber.add_response("head_bucket", {"ResponseMetadata": {"HTTPHeaders": {}}})
        with stubber, caplog.at_level("WARNING", logger="deadline.job_attachments.download"):
            mock_vfs_manager = self._mount(tmp_path, client, self._manifests(test_manifest_one))

        assert self._regions_passed(mock_vfs_manager) == [self.SESSION_REGION]
        warnings = [
            r.getMessage()
            for r in caplog.records
            if r.name == "deadline.job_attachments.download" and r.levelname == "WARNING"
        ]
        assert len(warnings) == 1
        assert "x-amz-bucket-region" in warnings[0]
        assert self.BUCKET in warnings[0]
        assert self.SESSION_REGION in warnings[0]

    def test_uses_bucket_region_with_real_s3_client_sending_expected_bucket_owner(
        self, tmp_path: Path, test_manifest_one: dict
    ) -> None:
        # A session object unique to this test, so get_s3_client's lru_cache returns the
        # same client here and inside mount_vfs_from_manifests, and no other test's client.
        session = boto3.Session(
            region_name=self.SESSION_REGION,
            aws_access_key_id="testing",
            aws_secret_access_key="testing",
        )
        account_id = "123456789012"
        with patch.object(aws_clients, "get_account_id", return_value=account_id):
            client = aws_clients.get_s3_client(session=session)
            stubber = Stubber(client)
            stubber.add_response(
                "head_bucket",
                {"ResponseMetadata": {"HTTPHeaders": {"x-amz-bucket-region": "us-east-2"}}},
                {"Bucket": self.BUCKET, "ExpectedBucketOwner": account_id},
            )
            with stubber:
                mock_vfs_manager = self._mount(
                    tmp_path, None, self._manifests(test_manifest_one), boto3_session=session
                )
                stubber.assert_no_pending_responses()

        assert self._regions_passed(mock_vfs_manager) == ["us-east-2"]

    def test_looks_up_bucket_region_once_for_multiple_roots(
        self, tmp_path: Path, test_manifest_one: dict
    ) -> None:
        client, stubber = self._stubbed_client()
        stubber.add_response(
            "head_bucket",
            {"ResponseMetadata": {"HTTPHeaders": {"x-amz-bucket-region": "us-east-2"}}},
            {"Bucket": self.BUCKET},
        )
        with (
            stubber,
            patch.object(client, "head_bucket", wraps=client.head_bucket) as spy_head_bucket,
        ):
            mock_vfs_manager = self._mount(
                tmp_path, client, self._manifests(test_manifest_one, count=3)
            )
            stubber.assert_no_pending_responses()

        # Extra calls would fail against the empty Stubber and be swallowed by the
        # fallback path, so count the calls directly.
        assert spy_head_bucket.call_count == 1
        assert self._regions_passed(mock_vfs_manager) == ["us-east-2"] * 3


class TestMountVfsFromManifestsInstanceRegion(_MountVfsRegionTestBase):
    """
    Tests that mount_vfs_from_manifests prefers the EC2 instance Region from instance
    metadata, then the bucket Region from HeadBucket, then the session Region.
    """

    SESSION_REGION = "us-east-1"

    @pytest.fixture
    def fetcher_cls(self) -> Any:
        """Patch the instance metadata Region fetcher at the download module boundary."""
        with patch.object(download, "InstanceMetadataRegionFetcher") as mock_cls:
            yield mock_cls

    def test_uses_instance_region_without_head_bucket(
        self,
        tmp_path: Path,
        test_manifest_one: dict,
        caplog: pytest.LogCaptureFixture,
        fetcher_cls: MagicMock,
    ) -> None:
        client = MagicMock()
        fetcher_cls.return_value.retrieve_region.return_value = "us-east-2"
        with caplog.at_level("INFO", logger=self.LOGGER):
            mock_vfs_manager = self._mount(tmp_path, client, self._manifests(test_manifest_one))

        assert self._regions_passed(mock_vfs_manager) == ["us-east-2"]
        client.head_bucket.assert_not_called()
        infos = [r.getMessage() for r in caplog.records if r.name == self.LOGGER]
        assert infos == [
            "Mounting the VFS with Region us-east-2 (from instance metadata), which differs "
            "from the session Region us-east-1."
        ]

    def test_uses_head_bucket_when_instance_region_unavailable(
        self,
        tmp_path: Path,
        test_manifest_one: dict,
        caplog: pytest.LogCaptureFixture,
        fetcher_cls: MagicMock,
    ) -> None:
        client, stubber = self._stubbed_client()
        stubber.add_response(
            "head_bucket",
            {"ResponseMetadata": {"HTTPHeaders": {"x-amz-bucket-region": "us-east-2"}}},
        )
        fetcher_cls.return_value.retrieve_region.return_value = None
        with stubber, caplog.at_level("INFO", logger=self.LOGGER):
            mock_vfs_manager = self._mount(tmp_path, client, self._manifests(test_manifest_one))
            stubber.assert_no_pending_responses()

        assert self._regions_passed(mock_vfs_manager) == ["us-east-2"]
        infos = [r.getMessage() for r in caplog.records if r.levelname == "INFO"]
        assert any(f"S3 bucket {self.BUCKET} is in Region us-east-2" in m for m in infos)
        assert not any("instance metadata" in m for m in infos)

    def test_uses_session_region_when_instance_and_bucket_region_unavailable(
        self,
        tmp_path: Path,
        test_manifest_one: dict,
        caplog: pytest.LogCaptureFixture,
        fetcher_cls: MagicMock,
    ) -> None:
        client, stubber = self._stubbed_client()
        stubber.add_client_error(
            "head_bucket",
            service_error_code="404",
            service_message="Not Found",
            http_status_code=404,
        )
        fetcher_cls.return_value.retrieve_region.return_value = None
        with stubber, caplog.at_level("INFO", logger=self.LOGGER):
            mock_vfs_manager = self._mount(tmp_path, client, self._manifests(test_manifest_one))

        assert self._regions_passed(mock_vfs_manager) == [self.SESSION_REGION]
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert warnings == [
            f"Could not determine the Region of S3 bucket {self.BUCKET}: An error occurred "
            "(404) when calling the HeadBucket operation: Not Found. "
            f"Falling back to Region {self.SESSION_REGION}."
        ]

    def test_falls_through_to_head_bucket_when_fetcher_raises(
        self,
        tmp_path: Path,
        test_manifest_one: dict,
        caplog: pytest.LogCaptureFixture,
        fetcher_cls: MagicMock,
    ) -> None:
        client, stubber = self._stubbed_client()
        stubber.add_response(
            "head_bucket",
            {"ResponseMetadata": {"HTTPHeaders": {"x-amz-bucket-region": "us-east-2"}}},
        )
        fetcher_cls.return_value.retrieve_region.side_effect = RuntimeError(
            "unexpected IMDS failure"
        )
        with stubber, caplog.at_level("DEBUG", logger=self.LOGGER):
            mock_vfs_manager = self._mount(tmp_path, client, self._manifests(test_manifest_one))
            stubber.assert_no_pending_responses()

        assert self._regions_passed(mock_vfs_manager) == ["us-east-2"]
        assert not [r for r in caplog.records if r.levelname == "WARNING"]
        assert any(
            r.levelname == "DEBUG" and "unexpected IMDS failure" in r.getMessage()
            for r in caplog.records
        )

    def test_uses_matching_instance_region_without_info_or_head_bucket(
        self,
        tmp_path: Path,
        test_manifest_one: dict,
        caplog: pytest.LogCaptureFixture,
        fetcher_cls: MagicMock,
    ) -> None:
        client = MagicMock()
        fetcher_cls.return_value.retrieve_region.return_value = self.SESSION_REGION
        with caplog.at_level("INFO", logger=self.LOGGER):
            mock_vfs_manager = self._mount(tmp_path, client, self._manifests(test_manifest_one))

        assert self._regions_passed(mock_vfs_manager) == [self.SESSION_REGION]
        client.head_bucket.assert_not_called()
        assert [r for r in caplog.records if r.name == self.LOGGER] == []

    def test_looks_up_instance_region_once_for_multiple_roots(
        self, tmp_path: Path, test_manifest_one: dict, fetcher_cls: MagicMock
    ) -> None:
        client = MagicMock()
        fetcher_cls.return_value.retrieve_region.return_value = "us-east-2"
        mock_vfs_manager = self._mount(
            tmp_path, client, self._manifests(test_manifest_one, count=3)
        )

        assert fetcher_cls.return_value.retrieve_region.call_count == 1
        assert self._regions_passed(mock_vfs_manager) == ["us-east-2"] * 3

    def test_falls_through_to_head_bucket_for_local_zone_instance(
        self,
        tmp_path: Path,
        test_manifest_one: dict,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # botocore derives "us-west-2-lax-1" from the Local Zone AZ "us-west-2-lax-1a",
        # which is not a Region, so the bucket Region from HeadBucket must be used.
        monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "false")
        client, stubber = self._stubbed_client()
        stubber.add_response(
            "head_bucket",
            {"ResponseMetadata": {"HTTPHeaders": {"x-amz-bucket-region": "us-west-2"}}},
        )
        with (
            patch("botocore.httpsession.URLLib3Session.send", _fake_imds_send("us-west-2-lax-1a")),
            stubber,
        ):
            mock_vfs_manager = self._mount(tmp_path, client, self._manifests(test_manifest_one))
            stubber.assert_no_pending_responses()

        assert self._regions_passed(mock_vfs_manager) == ["us-west-2"]


class TestGetInstanceRegion:
    """Tests _get_instance_region against botocore's real fetcher with its HTTP layer stubbed."""

    def test_returns_region_from_imdsv2(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "false")
        sent: list[Any] = []

        def fake_send(_self: Any, request: Any) -> Any:
            sent.append(request)
            if request.method == "PUT":
                return _FakeImdsResponse(200, "fake-token")
            return _FakeImdsResponse(200, "us-east-2b")

        with patch("botocore.httpsession.URLLib3Session.send", fake_send):
            assert download._get_instance_region() == "us-east-2"

        assert [r.method for r in sent] == ["PUT", "GET"]
        assert sent[0].url == "http://169.254.169.254/latest/api/token"
        assert sent[1].url == (
            "http://169.254.169.254/latest/meta-data/placement/availability-zone/"
        )
        assert sent[1].headers["x-aws-ec2-metadata-token"] == "fake-token"

    def test_returns_none_when_imds_unreachable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "false")

        def fake_send(_self: Any, request: Any) -> Any:
            raise ConnectTimeoutError(endpoint_url=request.url)

        with patch("botocore.httpsession.URLLib3Session.send", fake_send):
            assert download._get_instance_region() is None

    def test_returns_none_for_local_zone(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "false")
        with (
            patch("botocore.httpsession.URLLib3Session.send", _fake_imds_send("us-west-2-lax-1a")),
            caplog.at_level("DEBUG", logger="deadline.job_attachments.download"),
        ):
            assert download._get_instance_region() is None

        assert [r.getMessage() for r in caplog.records if r.levelname == "DEBUG"] == [
            "Ignoring instance metadata Region us-west-2-lax-1 because it is not a standard "
            "Region name."
        ]

    @pytest.mark.parametrize(
        ("region", "expected"),
        [
            pytest.param("us-east-1", True, id="us-east-1"),
            pytest.param("eu-west-2", True, id="eu-west-2"),
            pytest.param("ap-southeast-1", True, id="ap-southeast-1"),
            pytest.param("us-gov-west-1", True, id="us-gov-west-1"),
            pytest.param("cn-north-1", True, id="cn-north-1"),
            pytest.param("us-west-2-lax-1", False, id="local-zone"),
            pytest.param("us-east-1-wl1-bos-wlz-1", False, id="wavelength-zone"),
            pytest.param("us-east-1a", False, id="availability-zone"),
            pytest.param("", False, id="empty"),
        ],
    )
    def test_standard_region_pattern(self, region: str, expected: bool) -> None:
        assert bool(download._STANDARD_REGION_PATTERN.match(region)) is expected

    def test_returns_none_when_imds_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
        send = MagicMock()
        with patch("botocore.httpsession.URLLib3Session.send", send):
            assert download._get_instance_region() is None
        send.assert_not_called()


def test_get_manifests_by_session_action_id_task_based():
    s3_settings = JobAttachmentS3Settings(s3BucketName="test-bucket", rootPrefix="root")

    with patch(
        "deadline.job_attachments.download._list_s3_objects_with_error_handling"
    ) as mock_list:
        mock_list.return_value = [
            {
                "Key": "farm-0/queue-0/job-0/step-0/task-0/2025-05-06T02:58:03.824934Z_sessionaction-0-0/0_output"
            }
        ]

        with patch(
            "deadline.job_attachments.download.get_asset_root_and_manifest_from_s3"
        ) as mock_get:
            mock_get.return_value = ("/test/root", MagicMock())

            result = _get_manifests_by_session_action_id(
                s3_settings,
                "farm-0",
                "queue-0",
                "job-0",
                "step-0",
                "task-0",
                "sessionaction-0-0",
                None,
            )

            assert "/test/root" in result
            mock_list.assert_called_once()


def test_get_manifests_by_session_action_id_chunked_fallback():
    s3_settings = JobAttachmentS3Settings(s3BucketName="test-bucket", rootPrefix="root")

    with patch(
        "deadline.job_attachments.download._list_s3_objects_with_error_handling"
    ) as mock_list:
        mock_list.side_effect = [
            [],  # Empty first call (task prefix)
            [
                {
                    "Key": "farm-0/queue-0/job-0/step-0/2025-05-06T02:58:03.824934Z_sessionaction-0-0/0_output"
                }
            ],  # Found on fallback (step prefix)
        ]

        with patch(
            "deadline.job_attachments.download.get_asset_root_and_manifest_from_s3"
        ) as mock_get:
            mock_get.return_value = ("/test/root", MagicMock())

            result = _get_manifests_by_session_action_id(
                s3_settings,
                "farm-0",
                "queue-0",
                "job-0",
                "step-0",
                "task-0",
                "sessionaction-0-0",
                None,
            )

            assert "/test/root" in result
            assert mock_list.call_count == 2


def test_get_manifests_by_session_action_id_no_manifests_found():
    """Test _get_manifests_by_session_action_id when no manifests are found in either task or step prefix."""
    s3_settings = JobAttachmentS3Settings(s3BucketName="test-bucket", rootPrefix="root")

    with patch(
        "deadline.job_attachments.download._list_s3_objects_with_error_handling"
    ) as mock_list:
        mock_list.side_effect = [JobAttachmentsError("Not found"), JobAttachmentsError("Not found")]

        result = _get_manifests_by_session_action_id(
            s3_settings, "farm-0", "queue-0", "job-0", "step-0", "task-0", "sessionaction-0-0", None
        )

        assert result == {}
        assert mock_list.call_count == 2


def test_get_tasks_manifests_keys_chunked_and_task_based_with_latest():
    mock_s3_client = MagicMock()
    mock_paginator = MagicMock()
    mock_s3_client.get_paginator.return_value = mock_paginator
    mock_paginator.paginate.return_value = [
        {
            "Contents": [
                {"Key": "step-0/2025-05-06T02:58:03.824934Z_sessionaction-0-0/0_output"},  # Chunked
                {
                    "Key": "step-0/task-0/2025-05-06T02:58:03.824934Z_sessionaction-0-1/0_output"
                },  # Newer task-based
                {
                    "Key": "step-0/task-0/2024-05-06T02:58:03.824934Z_sessionaction-1-1/0_output"
                },  # Older task-based
            ]
        }
    ]

    with patch("deadline.job_attachments.download.get_s3_client", return_value=mock_s3_client):
        result = _get_tasks_manifests_keys_from_s3(
            "prefix/", "bucket", None, select_latest_per_task=True
        )

        assert len(result) == 2
        assert "step-0/2025-05-06T02:58:03.824934Z_sessionaction-0-0/0_output" in result
        assert "step-0/task-0/2025-05-06T02:58:03.824934Z_sessionaction-0-1/0_output" in result


def test_get_manifests_by_session_action_id_regex_matching():
    """Test that _get_manifests_by_session_action_id correctly matches session action IDs using regex."""
    s3_settings = JobAttachmentS3Settings(s3BucketName="test-bucket", rootPrefix="root")

    with patch(
        "deadline.job_attachments.download._list_s3_objects_with_error_handling"
    ) as mock_list:
        # Mock S3 contents with various files, only one should match the session action ID
        mock_list.return_value = [
            {"Key": "prefix/20241225T120000_sessionaction-1-0/manifest_output"},  # Should match
            {"Key": "prefix/other_file"},  # Should not match
            {"Key": "prefix/20241225T130000_sessionaction-2-0/manifest_output"},  # Should not match
            {"Key": "prefix/no_output_suffix"},  # Should not match
        ]

        with patch(
            "deadline.job_attachments.download.get_asset_root_and_manifest_from_s3"
        ) as mock_get:
            mock_get.return_value = ("/test/root", MagicMock())

            result = _get_manifests_by_session_action_id(
                s3_settings,
                "farm-0",
                "queue-0",
                "job-0",
                "step-0",
                "task-0",
                "sessionaction-1-0",  # This should only match the first file
                None,
            )

            assert "/test/root" in result
            # Should only call get_asset_root_and_manifest_from_s3 once for the matching file
            mock_get.assert_called_once_with(
                "prefix/20241225T120000_sessionaction-1-0/manifest_output", "test-bucket", None
            )


def test_get_tasks_manifests_keys_chunked_and_task_based_without_latest():
    mock_s3_client = MagicMock()
    mock_paginator = MagicMock()
    mock_s3_client.get_paginator.return_value = mock_paginator
    mock_paginator.paginate.return_value = [
        {
            "Contents": [
                {"Key": "step-0/2025-05-06T02:58:03.824934Z_sessionaction-0-0/0_output"},  # Chunked
                {
                    "Key": "step-0/task-0/2025-05-06T02:58:03.824934Z_sessionaction-0-1/0_output"
                },  # Newer task-based
                {
                    "Key": "step-0/task-0/2024-05-06T02:58:03.824934Z_sessionaction-1-1/0_output"
                },  # Older task-based
            ]
        }
    ]

    with patch("deadline.job_attachments.download.get_s3_client", return_value=mock_s3_client):
        result = _get_tasks_manifests_keys_from_s3(
            "prefix/", "bucket", None, select_latest_per_task=False
        )

        assert len(result) == 3
        assert "step-0/2025-05-06T02:58:03.824934Z_sessionaction-0-0/0_output" in result
        assert "step-0/task-0/2025-05-06T02:58:03.824934Z_sessionaction-0-1/0_output" in result
        assert "step-0/task-0/2024-05-06T02:58:03.824934Z_sessionaction-1-1/0_output" in result


def test_get_output_manifests_by_asset_root_with_session_action_id():
    s3_settings = JobAttachmentS3Settings(s3BucketName="test-bucket", rootPrefix="root")

    with patch("deadline.job_attachments.download._get_manifests_by_session_action_id") as mock_get:
        mock_get.return_value = {"/test/root": [MagicMock()]}

        result = get_output_manifests_by_asset_root(
            s3_settings, "farm-1", "queue-1", "job-1", "step-1", "task-1", "session-1", None
        )

        assert "/test/root" in result
        mock_get.assert_called_once_with(
            s3_settings, "farm-1", "queue-1", "job-1", "step-1", "task-1", "session-1", None
        )


def test_get_output_manifests_by_asset_root_chronological_merge_chunked():
    """Test chronological merging of manifests for chunked-based paths with different timestamps."""
    s3_settings = JobAttachmentS3Settings(s3BucketName="test-bucket", rootPrefix="root")

    # Create two manifests with different content for the same asset root
    older_manifest_dict = {
        "hashAlg": "xxh128",
        "manifestVersion": "2023-03-03",
        "paths": [
            {
                "hash": "a96ddfc33590cd7d2391f1972f66a72a",
                "mtime": 1111111111111111,
                "path": "file.txt",
                "size": 10,
            }
        ],
        "totalSize": 10,
    }
    newer_manifest_dict = {
        "hashAlg": "xxh128",
        "manifestVersion": "2023-03-03",
        "paths": [
            {
                "hash": "b96ddfc33590cd7d2391f1972f66a72b",
                "mtime": 2222222222222222,
                "path": "file.txt",
                "size": 20,
            }
        ],
        "totalSize": 20,
    }

    older_manifest = decode_manifest(json.dumps(older_manifest_dict))
    newer_manifest = decode_manifest(json.dumps(newer_manifest_dict))

    # Mock the S3 calls
    with (
        patch("deadline.job_attachments.download._get_tasks_manifests_keys_from_s3") as mock_keys,
        patch(
            "deadline.job_attachments.download._get_asset_root_and_manifest_from_s3_with_last_modified"
        ) as mock_get_manifest,
    ):
        # Two chunked session actions under same step with different timestamps
        mock_keys.return_value = [
            "step-0/2024-05-06T02:58:03.824934Z_sessionaction-0-0/0_output",  # Older
            "step-0/2025-05-06T02:58:03.824934Z_sessionaction-1-0/0_output",  # Newer
        ]

        # Return manifests with timestamps - older first, then newer
        mock_get_manifest.side_effect = [
            ("/test/root", datetime(2024, 5, 6, 2, 58, 3), older_manifest),
            ("/test/root", datetime(2025, 5, 6, 2, 58, 3), newer_manifest),
        ]

        result = get_output_manifests_by_asset_root(
            s3_settings, "farm-1", "queue-1", "job-1", "step-1"
        )

        # Should have one asset root with one merged manifest
        assert len(result) == 1
        assert "/test/root" in result
        assert len(result["/test/root"]) == 1

        # The merged manifest should contain the newer file (newer overwrites older)
        merged_manifest = result["/test/root"][0]
        assert len(merged_manifest.paths) == 1
        assert merged_manifest.paths[0].hash == "b96ddfc33590cd7d2391f1972f66a72b"
        assert merged_manifest.paths[0].size == 20


def test_get_output_manifests_by_asset_root_multiple_asset_roots():
    """Test chronological merging with multiple asset roots."""
    s3_settings = JobAttachmentS3Settings(s3BucketName="test-bucket", rootPrefix="root")

    # Create manifests for different asset roots
    manifest_root1 = decode_manifest(
        json.dumps(
            {
                "hashAlg": "xxh128",
                "manifestVersion": "2023-03-03",
                "paths": [
                    {
                        "hash": "a96ddfc33590cd7d2391f1972f66a72a",
                        "mtime": 1111111111111111,
                        "path": "file1.txt",
                        "size": 10,
                    }
                ],
                "totalSize": 10,
            }
        )
    )
    manifest_root2 = decode_manifest(
        json.dumps(
            {
                "hashAlg": "xxh128",
                "manifestVersion": "2023-03-03",
                "paths": [
                    {
                        "hash": "b96ddfc33590cd7d2391f1972f66a72b",
                        "mtime": 2222222222222222,
                        "path": "file2.txt",
                        "size": 20,
                    }
                ],
                "totalSize": 20,
            }
        )
    )

    with (
        patch("deadline.job_attachments.download._get_tasks_manifests_keys_from_s3") as mock_keys,
        patch(
            "deadline.job_attachments.download._get_asset_root_and_manifest_from_s3_with_last_modified"
        ) as mock_get_manifest,
    ):
        mock_keys.return_value = ["manifest1", "manifest2"]
        mock_get_manifest.side_effect = [
            ("/root1", datetime(2024, 5, 6), manifest_root1),
            ("/root2", datetime(2024, 5, 7), manifest_root2),
        ]

        result = get_output_manifests_by_asset_root(s3_settings, "farm-1", "queue-1", "job-1")

        assert len(result) == 2
        assert "/root1" in result
        assert "/root2" in result
        assert len(result["/root1"]) == 1
        assert len(result["/root2"]) == 1


def test_list_s3_objects_with_error_handling_no_contents():
    """Test _list_s3_objects_with_error_handling when S3 returns no Contents."""
    mock_s3_client = MagicMock()
    mock_paginator = MagicMock()
    mock_s3_client.get_paginator.return_value = mock_paginator
    mock_paginator.paginate.return_value = [{}]  # No Contents key

    with patch("deadline.job_attachments.download.get_s3_client", return_value=mock_s3_client):
        with pytest.raises(JobAttachmentsError, match="Unable to find asset manifest"):
            _list_s3_objects_with_error_handling("bucket", "prefix/", None)


def test_get_tasks_manifests_keys_chunked_only():
    """Test _get_tasks_manifests_keys_from_s3 with only chunked manifests (no task-based)."""
    mock_s3_client = MagicMock()
    mock_paginator = MagicMock()
    mock_s3_client.get_paginator.return_value = mock_paginator
    mock_paginator.paginate.return_value = [
        {
            "Contents": [
                {"Key": "step-0/2025-05-06T02:58:03.824934Z_sessionaction-0-0/0_output"},
                {"Key": "step-0/2025-05-06T03:58:03.824934Z_sessionaction-1-0/0_output"},
            ]
        }
    ]

    with patch("deadline.job_attachments.download.get_s3_client", return_value=mock_s3_client):
        result = _get_tasks_manifests_keys_from_s3(
            "prefix/", "bucket", None, select_latest_per_task=True
        )

        assert len(result) == 2
        assert all("task-" not in key for key in result)


def test_merge_asset_manifests_sorted_same_timestamp():
    """Test _merge_asset_manifests_sorted_asc_by_last_modified with manifests having same timestamp."""
    # Create two manifests with same timestamp but different content
    manifest1 = decode_manifest(
        json.dumps(
            {
                "hashAlg": "xxh128",
                "manifestVersion": "2023-03-03",
                "paths": [
                    {
                        "hash": "a96ddfc33590cd7d2391f1972f66a72a",
                        "mtime": 1111111111111111,
                        "path": "file.txt",
                        "size": 10,
                    }
                ],
                "totalSize": 10,
            }
        )
    )
    manifest2 = decode_manifest(
        json.dumps(
            {
                "hashAlg": "xxh128",
                "manifestVersion": "2023-03-03",
                "paths": [
                    {
                        "hash": "b96ddfc33590cd7d2391f1972f66a72b",
                        "mtime": 2222222222222222,
                        "path": "file.txt",
                        "size": 20,
                    }
                ],
                "totalSize": 20,
            }
        )
    )

    same_timestamp = datetime(2024, 5, 6, 2, 58, 3)
    manifests_with_timestamps = [
        (same_timestamp, manifest1),
        (same_timestamp, manifest2),
    ]

    result = _merge_asset_manifests_sorted_asc_by_last_modified(manifests_with_timestamps)

    # Should merge successfully even with same timestamps
    assert result is not None
    assert len(result.paths) == 1
    # The second manifest should overwrite the first (stable sort behavior)
    assert result.paths[0].hash == "b96ddfc33590cd7d2391f1972f66a72b"


def test_get_new_copy_file_path_file_collisions(tmp_path: Path) -> None:
    """Tests that copying files append the correct number"""
    existing_files = [
        tmp_path / "test_col.txt",
        tmp_path / "test_col (1).txt",
        tmp_path / "test_col (2).txt",
        tmp_path / "test_col (3).txt",
        tmp_path / "test_skip.txt",
        tmp_path / "test_skip (1).txt",
        tmp_path / "test_skip (2).txt",
        tmp_path / "test_skip (4).txt",
        tmp_path / "test_original.txt",
        tmp_path / "test_overlapping_path_but_original.txt",
        tmp_path / "test_overlapping_path_but_original (1).txt",
    ]
    for path in existing_files:
        with open(str(path), "w") as f:
            f.write("I am a pre-existing file, not downloaded by Job Attachment.")

    assert set(existing_files) == set([path for path in tmp_path.glob("**/*") if path.is_file()])

    expected_files = [
        tmp_path / "test_col (4).txt",
        tmp_path / "test_skip (3).txt",
        tmp_path / "test_original (1).txt",
        tmp_path / "test_overlapping_path_but_original (2).txt",
        tmp_path / "test_overlapping_path_but_original (1) (1).txt",
    ]

    input_paths = [
        tmp_path / "test_col.txt",
        tmp_path / "test_skip.txt",
        tmp_path / "test_original.txt",
        tmp_path / "test_overlapping_path_but_original.txt",
        tmp_path / "test_overlapping_path_but_original (1).txt",
    ]

    test_lock = Lock()
    test_dict: DefaultDict[str, int] = DefaultDict(int)
    results = []
    for input_path in input_paths:
        results.append(_get_new_copy_file_path(input_path, test_lock, test_dict))

    assert set(expected_files) == set(results)
    assert test_dict[str(tmp_path / "test_col.txt")] == 4
    assert test_dict[str(tmp_path / "test_skip.txt")] == 3
    assert test_dict[str(tmp_path / "test_original.txt")] == 1
    assert test_dict[str(tmp_path / "test_overlapping_path_but_original.txt")] == 2
    assert test_dict[str(tmp_path / "test_overlapping_path_but_original (1).txt")] == 1


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Uses POSIX absolute paths; equivalent Windows coverage is not needed for this logic.",
)
@pytest.mark.parametrize(
    "malicious_path",
    [
        "../../../../../../../../etc/cron.d/evil",  # relative traversal escaping the root
        "/etc/cron.d/evil",  # absolute path that discards the download dir
        "subdir/../../../../etc/passwd",  # traversal after a valid-looking prefix
    ],
)
def test_download_file_rejects_paths_outside_download_dir(tmp_path, malicious_path):
    """
    Regression test for the path traversal vulnerability where a manifest path that is
    absolute or contains ".." segments could escape the download directory and cause an
    arbitrary file write on the worker host. download_file must reject such paths with
    PathOutsideDirectoryError before attempting any download or filesystem write.
    """
    file_path = ManifestPathv2023_03_03(
        path=malicious_path,
        hash="a" * 32,
        size=1,
        mtime=1234000000,
    )

    mock_s3_client = MagicMock()
    mock_transfer_manager = MagicMock()
    mock_lock = MagicMock()
    mock_collision_dict = MagicMock()

    download_dir = str(tmp_path / "session-dir")

    with (
        patch(
            f"{deadline.__package__}.job_attachments.download.get_s3_client",
            return_value=mock_s3_client,
        ),
        patch(
            f"{deadline.__package__}.job_attachments.download.get_s3_transfer_manager",
            return_value=mock_transfer_manager,
        ),
        patch("pathlib.Path.mkdir") as mock_mkdir,
    ):
        with pytest.raises(PathOutsideDirectoryError):
            download_file(
                file_path,
                HashAlgorithm.XXH128,
                download_dir,
                mock_lock,
                mock_collision_dict,
                "test-bucket",
                "rootPrefix/Data",
                mock_s3_client,
            )

    # No directory should have been created and no download attempted for a rejected path.
    mock_mkdir.assert_not_called()
    mock_transfer_manager.download.assert_not_called()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Uses POSIX absolute paths; equivalent Windows coverage is not needed for this logic.",
)
def test_download_file_allows_path_within_download_dir(tmp_path):
    """
    A manifest path that stays within the download directory (including internal ".."
    segments that do not escape) must be accepted and downloaded normally.
    """
    file_path = ManifestPathv2023_03_03(
        path="a/b/../c/frame.txt",  # resolves to <download_dir>/a/c/frame.txt
        hash="d" * 32,
        size=1,
        mtime=1234000000,
    )

    mock_s3_client = MagicMock()
    mock_future = MagicMock()
    mock_transfer_manager = MagicMock()
    mock_transfer_manager.download.return_value = mock_future
    mock_future.result.return_value = None
    mock_lock = MagicMock()
    mock_collision_dict: DefaultDict[str, int] = DefaultDict(int)

    download_dir = str(tmp_path / "session-dir")

    with (
        patch(
            f"{deadline.__package__}.job_attachments.download.get_s3_client",
            return_value=mock_s3_client,
        ),
        patch(
            f"{deadline.__package__}.job_attachments.download.get_s3_transfer_manager",
            return_value=mock_transfer_manager,
        ),
        patch("pathlib.Path.mkdir"),
        patch("os.utime"),
    ):
        download_file(
            file_path,
            HashAlgorithm.XXH128,
            download_dir,
            mock_lock,
            mock_collision_dict,
            "test-bucket",
            "rootPrefix/Data",
            mock_s3_client,
        )

    # The download should have been attempted, and the target must stay within the download dir.
    mock_transfer_manager.download.assert_called_once()
    fileobj_path = mock_transfer_manager.download.call_args.kwargs["fileobj"]
    resolved_root = str(Path(download_dir).resolve())
    assert os.path.commonpath([resolved_root, os.path.normpath(fileobj_path)]) == resolved_root


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="The prefix is only applied on Windows, so there is nothing to leak elsewhere.",
)
def test_download_summary_paths_do_not_carry_the_unc_prefix(tmp_path: Path):
    r"""
    The prefix survives internally but is stripped where paths are surfaced.

    `download_file` returns the path it actually wrote to, which for a long destination
    carries `\\?\`. Two consumers want different forms of that value:

    - `_set_fs_group` passes each string to `win32security.GetFileSecurity`/
      `SetFileSecurity`, which go through the Win32 normalization the prefix exists to
      bypass -- so an unprefixed >MAX_PATH path fails there.
    - the summary statistics land in JSON output that many tools cannot parse in the
      `\\?\` form.

    So `_download_files_parallel` keeps the prefix and `get_download_summary_statistics`
    strips it. Stripping earlier would break the win32 calls; stripping later would leak.
    """
    # A destination long enough that download_file must prefix it.
    long_dir = tmp_path
    while len(str(long_dir)) < WINDOWS_MAX_PATH_LENGTH:
        long_dir = long_dir / ("d" * 10)
    first_long_component = tmp_path / long_dir.relative_to(tmp_path).parts[0]
    os.makedirs(WINDOWS_UNC_PATH_STRING_PREFIX + str(long_dir), exist_ok=True)

    file_path = ManifestPathv2023_03_03(path="scene.ma", hash="filehash", size=4, mtime=1234000000)

    def fake_download(bucket, key, fileobj, subscribers):
        # Stand in for S3 by creating the file the real transfer manager would write.
        with open(_get_long_path_compatible_path(fileobj), "wb") as f:
            f.write(b"data")
        future = MagicMock()
        future.result.return_value = None
        return future

    mock_transfer_manager = MagicMock()
    mock_transfer_manager.download.side_effect = fake_download

    # pytest's tmp_path teardown cannot remove a >MAX_PATH tree, so drop it here through
    # the prefix rather than leaving an error at teardown.
    try:
        with (
            patch(
                f"{deadline.__package__}.job_attachments.download.get_s3_client",
                return_value=MagicMock(),
            ),
            patch(
                f"{deadline.__package__}.job_attachments.download.get_s3_transfer_manager",
                return_value=mock_transfer_manager,
            ),
        ):
            downloaded = download._download_files_parallel(
                files=[file_path],
                hash_algorithm=HashAlgorithm.XXH128,
                num_download_workers=1,
                local_download_dir=str(long_dir),
                s3_bucket="test-bucket",
                cas_prefix="rootPrefix/Data",
                s3_client=MagicMock(),
            )

        # The internal value keeps the prefix, so consumers that hand it to win32 APIs
        # still work.
        assert len(downloaded) == 1
        written = downloaded[0]
        assert os.path.isfile(_get_long_path_compatible_path(written))
        assert written.startswith(WINDOWS_UNC_PATH_STRING_PREFIX), (
            "The internal path must keep the prefix -- _set_fs_group passes it to "
            f"win32security, which cannot take a bare long path. Got: {written[:60]}"
        )

        # The surfaced value does not.
        summary = ProgressTracker(
            status=ProgressStatus.DOWNLOAD_IN_PROGRESS, total_files=1, total_bytes=4
        ).get_download_summary_statistics({str(long_dir): downloaded})
        reported = summary.downloaded_files[0]
        assert not reported.startswith(WINDOWS_UNC_PATH_STRING_PREFIX), (
            f"The summary path leaked the internal prefix: {reported[:60]}"
        )
        assert len(reported) > WINDOWS_MAX_PATH_LENGTH, (
            "The destination must be long enough that the prefix was applied, otherwise "
            "this test would pass without exercising the strip."
        )
    finally:
        shutil.rmtree(
            WINDOWS_UNC_PATH_STRING_PREFIX + str(first_long_component), ignore_errors=True
        )


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="_set_fs_permission_for_windows raises EnvironmentError off Windows.",
)
def test_set_fs_permission_prefixes_both_files_and_directories(tmp_path: Path):
    r"""
    Every path handed to the win32 security APIs is prefixed, directories included.

    `_set_fs_permission_for_windows` works in two passes. Pass 1 uses the file paths it
    was given; pass 2 rebuilds each parent directory from the *unprefixed* `local_root`
    (os_file_permission.py:136). Under a >MAX_PATH root the deeper directories exceed the
    limit, so before this fix pass 2 failed on exactly the trees pass 1 had just handled
    -- `GetFileSecurity` raises `win32security.error`, surfacing as `AssetSyncError`.
    `sync_inputs` therefore still failed on a long download root, one step later.

    `_change_permission_for_windows` is patched because the real call needs a resolvable
    account name; the assertion is about the strings it receives, which is what the Win32
    normalization acts on.
    """
    long_root = tmp_path
    while len(str(long_root)) < WINDOWS_MAX_PATH_LENGTH:
        long_root = long_root / ("d" * 10)
    first_long_component = tmp_path / long_root.relative_to(tmp_path).parts[0]

    long_file = long_root / "nested" / "scene.ma"
    os.makedirs(WINDOWS_UNC_PATH_STRING_PREFIX + str(long_file.parent), exist_ok=True)
    with open(WINDOWS_UNC_PATH_STRING_PREFIX + str(long_file), "wb") as f:
        f.write(b"data")

    settings = WindowsFileSystemPermissionSettings(
        os_user="test-user",
        dir_mode=WindowsPermissionEnum.FULL_CONTROL,
        file_mode=WindowsPermissionEnum.FULL_CONTROL,
    )

    try:
        with patch(
            f"{deadline.__package__}.job_attachments.os_file_permission._change_permission_for_windows"
        ) as mock_change_permission:
            _set_fs_permission_for_windows(
                file_paths=[str(_get_long_path_compatible_path(long_file))],
                local_root=str(long_root),
                fs_permission_settings=settings,
            )

        received = [call_args.args[0] for call_args in mock_change_permission.call_args_list]
        assert received, "no permission changes were attempted"

        # The directory pass is the point of this test, so fail loudly if it did not run.
        prefixed_file = str(_get_long_path_compatible_path(long_file))
        assert [path for path in received if path != prefixed_file], (
            f"pass 2 never ran, so this test proves nothing about directories: {received}"
        )

        unprefixed = [
            path for path in received if not path.startswith(WINDOWS_UNC_PATH_STRING_PREFIX)
        ]
        assert not unprefixed, (
            "these paths reach win32security without the prefix and fail past MAX_PATH: "
            f"{unprefixed}"
        )
    finally:
        shutil.rmtree(
            WINDOWS_UNC_PATH_STRING_PREFIX + str(first_long_component), ignore_errors=True
        )
