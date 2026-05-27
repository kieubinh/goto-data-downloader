# GoTo Data Downloader

A small Python CLI for downloading your own GoTo Connect call recordings and
exporting call metadata from the GoTo APIs.

This repository intentionally contains no recordings, transcripts, call exports,
tokens, customer data, or account-specific configuration. Generated files are
ignored by Git by default because they can contain private data.

## What It Does

- Downloads GoTo Connect call recordings for a UTC date range.
- Writes a resumable `manifest.csv` so interrupted runs can continue.
- Exports `call_metadata.csv` and `recording_metadata.csv` when you only need
  report data.
- Optionally transcribes local recordings with `faster-whisper`, including
  multilingual, parallel, resumable local transcription.
- Supports either a direct OAuth access token or Personal Access Token exchange.
- Uses only the Python standard library for downloading; transcription is an
  optional extra.

## Requirements

- Python 3.10 or newer.
- A GoTo user/account that is allowed to access call reports and recordings.
- GoTo OAuth scopes:
  - `cr.v1.read`
  - `recording.v1.read`
  - `users.v1.read` is optional, but useful when you want the tool to discover
    your account key.

## Install

```powershell
git clone https://github.com/YOUR-USER/goto-data-downloader.git
cd goto-data-downloader
python -m pip install -e .
```

Or run directly from a checked-out copy:

```powershell
python -m goto_data_downloader --help
```

If the `goto-data-downloader` command is not on your shell `PATH`, use
`python -m goto_data_downloader` in the examples below.

For local transcription support:

```powershell
python -m pip install -e ".[transcribe]"
```

## Configure

Copy `.env.example` to `.env` and fill in your own GoTo values:

```powershell
Copy-Item .env.example .env
```

You can provide either:

- `GOTO_ACCESS_TOKEN`, or
- `GOTO_PAT`, `GOTO_CLIENT_ID`, and `GOTO_CLIENT_SECRET`.

When using a Personal Access Token, the GoTo OAuth client must allow the
Personal Access Token grant type and must have the same scopes as the PAT.

If your token does not have `users.v1.read`, set `GOTO_ACCOUNT_KEY` explicitly.

## Preflight

Run this before a large export:

```powershell
goto-data-downloader --preflight `
  --start 2026-01-01T00:00:00Z `
  --end 2026-01-02T00:00:00Z
```

## Download Recordings

```powershell
goto-data-downloader `
  --start 2026-01-01T00:00:00Z `
  --end 2026-01-08T00:00:00Z `
  --output downloads/january-week-1 `
  --timezone Australia/Sydney
```

The output folder will contain:

- audio files
- `manifest.csv`
- `recording_list_state.json`

If the run is interrupted, run the same command again and it will resume from
the manifest and state files.

## Export Metadata Only

```powershell
goto-data-downloader `
  --metadata-only `
  --start 2026-01-01T00:00:00Z `
  --end 2026-01-08T00:00:00Z `
  --output downloads/metadata
```

## Build A List First, Download Later

```powershell
goto-data-downloader --list-only --start 2026-01-01T00:00:00Z --end 2026-01-08T00:00:00Z
goto-data-downloader --download-only --start 2026-01-01T00:00:00Z --end 2026-01-08T00:00:00Z
```

## Transcribe Local Recordings

After installing the transcription extra, transcribe downloaded recordings:

```powershell
goto-transcribe-local `
  --input-dir downloads/january-week-1 `
  --output-dir transcripts-local `
  --pattern "*.mp3" `
  --model small `
  --workers 4 `
  --beam-size 1 `
  --vad-filter
```

The transcriber writes each file as `name.txt.part` first, then renames it to
`name.txt` only after the transcript is complete. If the process is stopped or
crashes, run the same command again and completed transcripts will be skipped.

Use multilingual models such as `small`, `medium`, or `large-v3` for mixed
English, Vietnamese, Chinese, or other languages. Avoid `.en` models for
non-English audio.

Useful options:

- `--workers 4` transcribes multiple files in parallel. Each worker loads its
  own model.
- `--beam-size 1` is faster; higher values can improve quality but slow down
  transcription.
- `--multilingual` helps when one recording contains multiple languages.
- `--task translate` outputs English translations instead of preserving the
  spoken language.
- `--local-files-only` uses the already-downloaded Hugging Face model cache and
  avoids model download checks.

## Privacy Notes

Downloaded audio and generated CSVs can contain personal information. The
included `.gitignore` excludes common output folders and media formats, but you
are still responsible for reviewing files before publishing a fork or opening a
pull request.

If a secret is committed by mistake, remove it from history and rotate it in
GoTo immediately.

## License

MIT
