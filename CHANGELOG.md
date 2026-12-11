## 0.3.2 (2026-12-11)

### Bug Fixes
* Hashing large files is much faster because files are now read in 128 KiB chunks instead of the smaller Python default (8 KiB on Python 3.13 and earlier). Read sizes are now the same on every supported Python version, and the resulting hashes don't change. (#119)
* If input files are removed or moved after a job submission starts but before they're hashed, you now get a single `MisconfiguredInputsError` that lists every missing file. Previously, the submission crashed with a `FileNotFoundError` stack trace that reported only the first missing file. (#118)
* Virtual file system (VFS) setup now refuses to follow symbolic links when it prepares the cache, manifest, and log directories in the session directory. This prevents ownership and permission changes from being applied to an unintended location. (#120)
## 0.3.1 (2026-12-02)

### Bug Fixes
* Fixed an issue where a job with a missing (404) or inaccessible (403) output manifest caused `deadline queue sync-output` to stop tracking per-job and per-task download status for every job in that run. Download results now identify which job and manifest each entry belongs to, and downloaded and skipped manifests are returned as separate lists. (#116)
## 0.3.0 (2026-11-30)

### Bug Fixes
* Incremental output downloads no longer fail with a `TypeError` if a queue's job attachment settings include fields this package doesn't recognize. Only the S3 bucket name and root prefix are read now, and any other fields are ignored. (#113)
* Incremental output downloads no longer have to stop when one output manifest is missing. Callers can opt in to skipping a manifest that S3 reports as missing (404, or 403 when only some manifests are affected) and get back the IDs of the affected jobs. If every manifest returns 403, the download still fails, since that points to a permissions problem. The default behavior hasn't changed. (#113)
## 0.2.0 (2026-11-25)

### BREAKING CHANGES
* Python 3.8 is no longer supported. The package now requires Python 3.9 or later (up to 3.14), so upgrade your Python environment before installing this release. (#110)
* `VFSProcessManager.build_launch_command()` now returns the launch command as a `List[str]` with one element per argument instead of a single string. If your code uses the return value as a string, update it to handle a list. (#108)

### Bug Fixes
* VFS mount points and prefixes that contain spaces or special characters now reach the VFS executable unchanged. The VFS process now starts without a shell. (#108)
* VFS launch and unmount commands now look for `sudo` only in fixed system directories (`/run/wrappers/bin`, `/usr/bin`, `/bin`). Before, they used whichever `sudo` came first on the calling process's `PATH`. (#108)
## 0.1.6 (2026-11-03)

### Bug Fixes
* Fixed a Windows-only problem where include and exclude glob patterns containing a "." path component, such as "./**" or "./cache/**", matched nothing. Since 0.1.4, an include like "./**" could produce an empty snapshot that still reported success, so outputs were not uploaded. An exclude like "./cache/**" excluded nothing. These patterns now match as expected. (#102)
## 0.1.5 (2026-09-29)

### Bug Fixes
* Fixed `get_account_id` hanging for up to 5 minutes on networks that block STS. The `sts:GetCallerIdentity` fallback now uses a 2 second connect and read timeout with at most 2 attempts. (#84)
* Fixed a redundant VFS log read on mount timeout. VFS process output is already forwarded to the application logger, so `VFSProcessManager.print_log_end` no longer reads the log file and is retained only for API compatibility. (#83)
## 0.1.4 (2026-09-03)

### Bug Fixes
* Fixed handling of Windows long paths (>260 characters) during output sync. Paths that exceed the MAX_PATH limit are now correctly prefixed to avoid file operation failures. (#68)
* The `\\?\` long path prefix is now applied regardless of the Windows `LongPathsEnabled` registry setting. Previously, the prefix was only added when the registry key was set, which meant it was skipped for DCC-hosted Python interpreters that don't declare `longPathAware` in their application manifest. The UNC path form has also been corrected. (#67)
## 0.1.3 (2026-07-15)

### Features
* Improved upload performance on Windows by caching the long-path registry check (avoiding repeated ctypes allocations) and deduplicating stat calls per file, ensuring consistent metadata between the hash cache and manifest. (`c9868d6`)

### Bug Fixes
* Fixed support for Windows long paths (>= MAX_PATH / 260 characters) in the upload flow. Files with long paths are now correctly resolved and uploaded. (`e75531b`)
## 0.1.2 (2026-07-03)
## 0.1.1 (2026-06-18)

### Features
* Improved S3 download and upload performance by setting `response_checksum_validation` to `when_required`, reducing unnecessary checksum validation overhead during file transfers. (#37)
## 0.1.0 (2026-05-01)

### BREAKING CHANGES
* `OutputDownloader` methods have been renamed as part of unifying the downloader API to also support downloading inputs. (#33)
    * download_job_output() → download()
    * get_output_paths_by_root() → get_paths_by_root()
    * outputs_by_root → paths_by_root
* get_sts_client() and get_caller_identity() have been removed (#31)

### Features
* Added a new `InputDownloader` class for downloading job input files with glob-style include filtering, mirroring the existing `OutputDownloader` capability. (#33)
* STS is no longer a required dependency, but may be used on older credentials providers when no account ID is provided. If your code relied on the previous STS-based behavior, no action is needed — the fallback still works — but you may be able to remove the STS endpoint for credential providers that already know the account (e.g., AssumeRole, static credentials with `AWS_ACCOUNT_ID`). (#31)


## 0.0.2 (2026-04-29)

### Features
* Added glob-style include filtering support for output downloads. You can now pass `include_filters` to `OutputDownloader` to selectively download only files matching specified patterns, and use `apply_include_filters()` to chain filters. (#21)


## 0.0.1 (2026-04-23)

Initial release of `deadline-job-attachments`, migrated from [aws-deadline/deadline-cloud@`83a363d8`](https://github.com/aws-deadline/deadline-cloud/commit/83a363d8).

### Features
* Path mapping now supports both boto3 response dicts and dataclass representations of storage profiles, providing more flexibility when working with storage profile path mapping. (#11, `fff7336`)

### Bug Fixes
* Fixed dependency job attachment syncing to use OVERWRITE mode instead of COPY mode. Previously, syncing dependency job attachments within the worker agent would incorrectly create new filenames with suffixes like `(1)` instead of overwriting existing files. (#11, `855d54f`)
* Improved the error message when a download directory cannot be created (e.g., due to cross-OS path incompatibility like Linux paths on macOS). Instead of a cryptic OSError, a clear message now explains the failure and suggests re-running the download to choose a valid local path. (#11, `92fc878`)

