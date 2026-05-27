from __future__ import annotations

import argparse
import os
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any


SUPPORTED_EXTENSIONS = {
    ".flac",
    ".m4a",
    ".mp3",
    ".mp4",
    ".mpeg",
    ".mpga",
    ".ogg",
    ".wav",
    ".webm",
}

_MODEL: Any = None
_PIPELINE: Any = None
_WORKER_CONFIG: dict[str, Any] = {}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Transcribe local audio recordings with faster-whisper."
    )
    parser.add_argument(
        "--input-dir",
        default="recordings",
        help="Folder containing audio files. Defaults to recordings.",
    )
    parser.add_argument(
        "--output-dir",
        default="transcripts-local",
        help="Folder for transcript .txt files. Defaults to transcripts-local.",
    )
    parser.add_argument(
        "--model",
        default="small",
        help=(
            "Whisper model name. Use multilingual models like small, medium, "
            "or large-v3 for non-English audio."
        ),
    )
    parser.add_argument(
        "--task",
        default="transcribe",
        choices=["transcribe", "translate"],
        help="Use transcribe to keep the spoken language, or translate to output English.",
    )
    parser.add_argument(
        "--device",
        default="cpu",
        choices=["cpu", "cuda"],
        help="Use cpu or cuda. Use cuda only with a working NVIDIA CUDA setup.",
    )
    parser.add_argument(
        "--compute-type",
        default="int8",
        help="Use int8 for CPU. Use float16 for CUDA.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help=(
            "Number of parallel transcription processes. Each worker loads its "
            "own model. Defaults to 1."
        ),
    )
    parser.add_argument(
        "--cpu-threads",
        type=int,
        default=None,
        help=(
            "CPU threads per worker. Defaults to auto when --workers > 1, "
            "otherwise faster-whisper default."
        ),
    )
    parser.add_argument(
        "--num-workers",
        type=int,
        default=1,
        help="faster-whisper internal workers per model. Defaults to 1.",
    )
    parser.add_argument(
        "--local-files-only",
        action="store_true",
        help=(
            "Load the model from the local Hugging Face cache only. Use after "
            "the model has downloaded once."
        ),
    )
    parser.add_argument(
        "--batched",
        action="store_true",
        help="Use faster-whisper BatchedInferencePipeline for higher throughput.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=8,
        help="Batch size for --batched mode. Higher is faster but uses more memory.",
    )
    parser.add_argument(
        "--vad-filter",
        action="store_true",
        help="Skip non-speech sections before transcription. Enabled by --batched.",
    )
    parser.add_argument(
        "--pattern",
        default="*.*",
        help="Glob pattern inside input-dir. Example: *.mp3",
    )
    parser.add_argument(
        "--language",
        default=None,
        help="Spoken language code, such as en, vi, or zh. Omit to auto-detect.",
    )
    parser.add_argument(
        "--multilingual",
        action="store_true",
        help="Detect language per segment. Useful when a file contains multiple languages.",
    )
    parser.add_argument(
        "--beam-size",
        type=int,
        default=5,
        help="Higher can improve quality but is slower. Defaults to 5.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Only process the first N matching files, useful for a quick test.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Regenerate transcripts that already exist.",
    )
    return parser.parse_args(argv)


def build_worker_config(args: argparse.Namespace) -> dict[str, Any]:
    workers = max(1, args.workers)
    cpu_threads = args.cpu_threads
    if cpu_threads is None:
        cpu_threads = max(1, (os.cpu_count() or 1) // workers) if workers > 1 else 0

    return {
        "model": args.model,
        "device": args.device,
        "compute_type": args.compute_type,
        "cpu_threads": cpu_threads,
        "num_workers": max(1, args.num_workers),
        "local_files_only": args.local_files_only,
        "task": args.task,
        "language": args.language,
        "beam_size": args.beam_size,
        "multilingual": args.multilingual,
        "batched": args.batched,
        "batch_size": args.batch_size,
        "vad_filter": args.vad_filter or args.batched,
    }


def init_worker(config: dict[str, Any]) -> None:
    global _MODEL, _PIPELINE, _WORKER_CONFIG

    from faster_whisper import BatchedInferencePipeline, WhisperModel

    _WORKER_CONFIG = config
    _MODEL = WhisperModel(
        config["model"],
        device=config["device"],
        compute_type=config["compute_type"],
        cpu_threads=config["cpu_threads"],
        num_workers=config["num_workers"],
        local_files_only=config["local_files_only"],
    )
    _PIPELINE = BatchedInferencePipeline(_MODEL) if config["batched"] else _MODEL


def output_path_for(audio_path: Path, output_dir: Path) -> Path:
    return output_dir / f"{audio_path.stem}.txt"


def is_complete_transcript(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def transcribe_one(job: dict[str, str]) -> dict[str, Any]:
    audio_path = Path(job["audio_path"])
    transcript_path = Path(job["transcript_path"])
    partial_transcript_path = transcript_path.with_name(f"{transcript_path.name}.part")
    config = _WORKER_CONFIG

    try:
        transcribe_args: dict[str, Any] = {
            "language": config["language"],
            "task": config["task"],
            "beam_size": config["beam_size"],
            "multilingual": config["multilingual"],
            "vad_filter": config["vad_filter"],
        }
        if config["batched"]:
            transcribe_args["batch_size"] = config["batch_size"]

        segments, info = _PIPELINE.transcribe(str(audio_path), **transcribe_args)
        text = "\n".join(segment.text.strip() for segment in segments if segment.text.strip())
        partial_transcript_path.write_text(text + "\n", encoding="utf-8")
        partial_transcript_path.replace(transcript_path)
        return {
            "ok": True,
            "audio": audio_path.name,
            "transcript": str(transcript_path),
            "language": info.language,
            "language_probability": info.language_probability,
        }
    except Exception as exc:
        try:
            partial_transcript_path.unlink(missing_ok=True)
        except OSError:
            pass
        return {
            "ok": False,
            "audio": audio_path.name,
            "error": str(exc),
        }


def build_jobs(
    audio_files: list[Path],
    output_dir: Path,
    overwrite: bool,
) -> tuple[list[dict[str, str]], int]:
    jobs: list[dict[str, str]] = []
    failures = 0

    for index, audio_path in enumerate(audio_files, start=1):
        transcript_path = output_path_for(audio_path, output_dir)
        if is_complete_transcript(transcript_path) and not overwrite:
            print(f"[{index}/{len(audio_files)}] Skipping existing {transcript_path}")
            continue

        if audio_path.stat().st_size == 0:
            failures += 1
            print(f"[{index}/{len(audio_files)}] Skipping empty file {audio_path}")
            continue

        jobs.append(
            {
                "audio_path": str(audio_path),
                "transcript_path": str(transcript_path),
            }
        )

    return jobs, failures


def iter_audio_files(input_dir: Path, pattern: str, limit: int | None) -> list[Path]:
    audio_files = [
        path
        for path in sorted(input_dir.glob(pattern))
        if path.is_file() and path.suffix.lower() in SUPPORTED_EXTENSIONS
    ]
    if limit is not None:
        audio_files = audio_files[:limit]
    return audio_files


def print_result(completed: int, total: int, result: dict[str, Any]) -> int:
    if result["ok"]:
        print(
            f"[{completed}/{total}] {result['audio']} -> {result['transcript']} "
            f"({result['language']}, {result['language_probability']:.2f})"
        )
        return 0

    print(f"[{completed}/{total}] Failed {result['audio']}: {result['error']}")
    return 1


def run_jobs(jobs: list[dict[str, str]], config: dict[str, Any], workers: int) -> int:
    failures = 0
    completed = 0

    if workers == 1:
        init_worker(config)
        try:
            for job in jobs:
                completed += 1
                failures += print_result(completed, len(jobs), transcribe_one(job))
        except KeyboardInterrupt:
            print(
                "\nStopped by user. Completed .txt files are kept; incomplete "
                ".txt.part files will be retried.",
                file=sys.stderr,
            )
            return 130
        return failures

    executor = ProcessPoolExecutor(
        max_workers=workers,
        initializer=init_worker,
        initargs=(config,),
    )
    futures = []
    try:
        futures = [executor.submit(transcribe_one, job) for job in jobs]
        for future in as_completed(futures):
            completed += 1
            failures += print_result(completed, len(jobs), future.result())
    except KeyboardInterrupt:
        for future in futures:
            future.cancel()
        terminate_workers = getattr(executor, "terminate_workers", None)
        if terminate_workers:
            terminate_workers()
        else:
            executor.shutdown(wait=False, cancel_futures=True)
        print(
            "\nStopped by user. Completed .txt files are kept; incomplete "
            ".txt.part files will be retried.",
            file=sys.stderr,
        )
        return 130
    else:
        executor.shutdown()
        return failures


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        print(
            "Missing dependency. Install it with: "
            "python -m pip install 'goto-data-downloader[transcribe]'",
            file=sys.stderr,
        )
        return 1

    input_dir = Path(args.input_dir)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    audio_files = iter_audio_files(input_dir, args.pattern, args.limit)
    if not audio_files:
        print(f"No supported audio files found in {input_dir}")
        return 0

    jobs, failures = build_jobs(audio_files, output_dir, args.overwrite)
    if not jobs:
        print("No files need transcription.")
        return 1 if failures else 0

    config = build_worker_config(args)
    workers = max(1, args.workers)
    print(
        f"Transcribing {len(jobs)} files with model={args.model}, device={args.device}, "
        f"compute_type={args.compute_type}, workers={workers}, "
        f"cpu_threads={config['cpu_threads']}, batched={args.batched}, "
        f"beam_size={args.beam_size}. The first run downloads the model."
    )

    result = run_jobs(jobs, config, workers)
    if result == 130:
        return result
    failures += result
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
