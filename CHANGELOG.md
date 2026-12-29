# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0/).

## [Unreleased]

## [0.2.0] - 2026-12-29

### Changed
- Embedding cache files are now written as compact JSON, making them smaller on disk

### Fixed
- Search and template lookup keep working when the index cache cannot be written or read

## [0.1.5] - 2026-12-15

### Changed

- Internal maintenance and tooling updates

## [0.1.4] - 2026-11-29

### Changed

- `.env` is read only from the working directory. Parent directories and the install location are no longer searched, and `os.environ` is no longer modified
- Indexing chunks are bounded by the embedding model's tokens (510 content tokens, so the 512-token window is never exceeded), not by characters. The cache schema is now `3`, so existing indexes are rebuilt on first use
- `template --json` exits 1 when no candidate qualifies. Text mode does the same
- `set-default` refuses to overwrite a malformed global config and reports bad input with `Error: ...` and exit 1
- `install-protocol` refuses AGENTS.md files with unmatched or duplicate markers, and invalid UTF-8, without writing
- Atomic writes keep an existing file's permission bits. New files use the umask default instead of 0600
- The `fastembed` dependency floor is raised to `>=0.9.1`

### Fixed

- `.gitignore.public` keeps `dist/`, so build output stays out of the public repository

## [0.1.3] - 2026-10-28

### Security

- Resolved critical and high severity dependency vulnerabilities

## [0.1.2] - 2026-10-28

### Added

- Added a version flag that reports the installed sem-ctx version

## [0.1.1] - 2026-06-06

### Added

- Specific search functionality for templates
