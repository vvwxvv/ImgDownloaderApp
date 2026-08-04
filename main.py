#!/usr/bin/env python3
"""
main.py — Image Downloader shell.

Pick a CSV, type the header holding the image URLs, hit Start Downloading.
Every row is fetched into the chosen folder (or into downloaded_images
next to the CSV) — the source file is never touched.

    img_url                      year  tag_en       order
    https://www/xx/rose_01.jpg   2017  Rose Garden  1
        ->  2017_Rose_Garden_1.jpg

Column fields accept comma-separated names, in the order they appear in
the filename:

    URL Header         img_url          the column holding the URL
    Filename Headers   year, tag_en     joined with "_" to name each file
                                        — leave empty to use the filename
                                        from the URL itself

A plain number works instead of a name for headerless CSVs, where 0 is
the first column.

Everything else is fixed below: separator, timeout, request delay, and
the fallback extension. Content-Type sniffing, filename sanitising, and
BOM stripping are handled inside assets/image_downloader.py, so
Excel-exported UTF-8 files and servers with vague headers both work
without extra UI controls.
"""

import logging
import sys
import traceback
from pathlib import Path

from src.ui_styles.ui_style_shell import run_shell
from src.assets.img_downloader import ImageDownloader

# ---- fixed defaults (not exposed in the UI) ------------------------------
DEFAULTS = dict(
    name_sep="_",                     # joins the filename parts
    default_ext=".jpg",               # when the server declares no Content-Type
    timeout=30,                       # seconds per request
    delay=0.2,                        # pause between requests, seconds
    overwrite=True,                   # always fetch; never skip existing files
    folder_name="downloaded_images",  # used when no folder is picked
    encoding="utf-8-sig",             # handles Excel's BOM
    max_errors_shown=10,              # keeps the result dialog readable
)


def resolve_config(relative_path: str) -> str:
    """
    Safely resolve paths whether running in VS Code or as a PyInstaller .exe
    """
    if hasattr(sys, "_MEIPASS"):
        # PyInstaller extracts files to a temporary _MEIPASS folder
        base_path = Path(sys._MEIPASS)
    else:
        # Running normally via python main.py
        base_path = Path(__file__).parent

    return str(base_path / relative_path)


def _split_names(raw) -> list:
    """
    Split a user-typed list of column names. Tolerates full-width commas
    and enumeration commas so a bilingual keyboard doesn't break input.
    A bare number becomes an int index for headerless CSVs.
    """
    if not raw:
        return []
    text = (str(raw)
            .replace("\uff0c", ",")   # ，
            .replace("\u3001", ",")   # 、
            .replace(";", ","))
    parts = [part.strip() for part in text.split(",") if part.strip()]
    return [int(p) if p.isdigit() else p for p in parts]


def _one_name(raw, fallback):
    """Resolve a single-column field, falling back when it's left empty."""
    names = _split_names(raw)
    return names[0] if names else fallback


class _CallbackHandler(logging.Handler):
    """Forward log records to the shell's log_callback."""

    def __init__(self, callback) -> None:
        super().__init__(level=logging.INFO)
        self._callback = callback

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._callback(record.getMessage())
        except Exception:  # noqa: BLE001 — logging must never break the run
            pass


def _build_logger(log_callback=None) -> logging.Logger:
    logger = logging.getLogger("image_downloader_ui")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(logging.Formatter("%(levelname)s - %(message)s"))
    logger.addHandler(stream)
    if log_callback:
        logger.addHandler(_CallbackHandler(log_callback))
    return logger


def _count_rows(csv_path: Path) -> int:
    """Rough row count so the progress bar has something to divide by."""
    try:
        with open(csv_path, "r", encoding=DEFAULTS["encoding"],
                  errors="replace") as fh:
            return max(sum(1 for _ in fh) - 1, 1)
    except OSError:
        return 1


def download_task(input_file: str,
                  url_col: str = "img_url",
                  name_cols: str = "",
                  output_dir: str = "",
                  progress_callback=None,
                  log_callback=None) -> str:
    source = Path(input_file)
    if not source.is_file():
        return f"'{source}' is not a valid CSV file."

    url_column = _one_name(url_col, "img_url")
    if not url_column and url_column != 0:
        return "Type the header that holds the image URLs."

    name_columns = _split_names(name_cols) or None
    destination = (Path(output_dir) if output_dir
                   else source.parent / DEFAULTS["folder_name"])

    logger = _build_logger(log_callback)
    logger.info("Reading %s", source.name)

    total = _count_rows(source)
    done = 0

    def on_progress(result):
        nonlocal done
        done += 1
        logger.info(str(result))
        if progress_callback:
            progress_callback(min(int(done / total * 100), 99))

    if progress_callback:
        progress_callback(5)

    downloader = ImageDownloader(
        url_col=url_column,
        name_cols=name_columns,
        name_sep=DEFAULTS["name_sep"],
        default_ext=DEFAULTS["default_ext"],
        timeout=DEFAULTS["timeout"],
        delay=DEFAULTS["delay"],
        overwrite=DEFAULTS["overwrite"],
        on_progress=on_progress,
    )

    try:
        results = downloader.run(
            source,
            output_dir=destination,
            encoding=DEFAULTS["encoding"],
        )
    except ValueError as exc:
        # raised when the URL / filename header isn't in the CSV
        return f"Could not read this file.\n\n{exc}"
    except Exception as exc:  # noqa: BLE001
        logger.error("Unexpected failure: %s", exc)
        return f"Unexpected error.\n\n{exc}"

    if progress_callback:
        progress_callback(100)

    saved = [r for r in results if r.status == "saved"]
    empty = [r for r in results if r.status == "skipped"]
    errors = [r for r in results if r.status == "error"]
    total_mb = sum(r.size_kb for r in saved) / 1024

    result = (
        f"Input file:  {source.name}\n"
        f"URL header:  {url_column}\n"
        f"Downloaded {len(saved)} image(s) — {total_mb:.1f} MB."
    )
    if name_columns:
        result += f"\nNamed by: {', '.join(str(c) for c in name_columns)}"
    if empty:
        result += f"\nSkipped {len(empty)} row(s) with an empty URL."
    if errors:
        shown = errors[: DEFAULTS["max_errors_shown"]]
        result += f"\n\nFailed ({len(errors)}):\n" + "\n".join(
            f"row {r.line}: {r.error}" for r in shown)
        if len(errors) > len(shown):
            result += f"\n… and {len(errors) - len(shown)} more."

    result += f"\n\nSaved to: {destination}"
    return result


if __name__ == "__main__":
    try:
        config_file = "src/configs/img_downloader_ui_config.json"
        resolved_path = resolve_config(config_file)

        sys.exit(run_shell(download_task, resolved_path))

    except Exception as e:
        # If the app crashes, catch the error and prevent the console from instantly closing
        print("A fatal error occurred before the UI could launch:\n")
        traceback.print_exc()
        input("\nPress Enter to exit...")
        sys.exit(1)