from __future__ import annotations

import csv
import mimetypes
import os
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Union
from urllib.parse import urlparse

import requests


# ── types ─────────────────────────────────────────────────────────────────────
ColRef = Union[str, int]   # header name  OR  0-based integer index


# ── result record ─────────────────────────────────────────────────────────────
@dataclass
class DownloadResult:
    line:     int
    filename: str
    url:      str
    status:   str          # "saved" | "skipped" | "error"
    size_kb:  float = 0.0
    error:    str   = ""
    raw_row:  list  = field(default_factory=list)   # 保存原始行

    def __str__(self) -> str:
        if self.status == "saved":
            return f"[{self.line:>4}] ✅  {self.size_kb:>7.1f} KB  → {self.filename}"
        if self.status == "skipped":
            return f"[{self.line:>4}] ⏭   already exists  → {self.filename}"
        return f"[{self.line:>4}] ❌  {self.error}"


# ── main class ────────────────────────────────────────────────────────────────
@dataclass
class ImageDownloader:
    """
    Parameters
    ----------
    url_col : str | int
        Column that contains the image URL.
        Pass a string to match a header name (case-insensitive).
        Pass an int to use a fixed 0-based column index (headerless CSVs).

    name_cols : list[str | int] | None
        Columns whose values are joined to build the output filename.
        Same str/int rules as url_col.
        If None, the filename is derived from the URL basename.

    name_sep : str
        Separator used when joining name_cols values.  Default: "_"

    extra_headers : dict
        Additional HTTP headers merged into every request.
        Useful for auth tokens or custom Referer values.

    default_ext : str
        Fallback file extension when the server doesn't declare Content-Type.
        Default: ".jpg"

    timeout : int
        HTTP request timeout in seconds.

    delay : float
        Pause between requests (seconds) to be polite to servers.

    overwrite : bool
        If True, re-download even if the file already exists.

    skip_missing_url : bool
        If True, silently skip rows where the URL column is empty.

    on_progress : callable | None
        Optional callback(result: DownloadResult) called after each row.
        Useful for GUI progress bars or custom logging.
    """

    url_col:          ColRef
    name_cols:        list[ColRef] | None = None
    name_sep:         str                 = "_"
    extra_headers:    dict                = field(default_factory=dict)
    default_ext:      str                 = ".jpg"
    timeout:          int                 = 10          # 改为 10 秒，更快超时
    delay:            float               = 0.2
    overwrite:        bool                = False
    skip_missing_url: bool                = True
    on_progress:      object              = None   # callable or None

    # ── internal ──────────────────────────────────────────────────────────
    _BASE_HEADERS: dict = field(init=False, repr=False, default_factory=lambda: {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        "Referer": "https://www.zhangliaoyuan.art/",
    })

    # ── public API ────────────────────────────────────────────────────────

    def run(
        self,
        csv_path:   str | Path,
        output_dir: str | Path = "downloaded_images",
        has_header: bool       = True,
        encoding:   str        = "utf-8-sig",
    ) -> list[DownloadResult]:
        """
        Download all images listed in *csv_path*.

        Parameters
        ----------
        csv_path   : path to the CSV file
        output_dir : root folder for saving images and reports.
                     Images will be placed in a subfolder named
                     `<csv_stem>_download_imgs` under this directory.
                     Error reports are saved directly in this root.
        has_header : True = first row is a header; False = headerless CSV
        encoding   : file encoding (default handles BOM-prefixed UTF-8)

        Returns
        -------
        List of DownloadResult objects — one per data row.
        """
        csv_path = Path(csv_path)
        base_dir = Path(output_dir)
        base_dir.mkdir(parents=True, exist_ok=True)

        # 图片存放子目录：<csv文件名>_download_imgs
        image_dir = base_dir / f"{csv_path.stem}_download_imgs"
        image_dir.mkdir(parents=True, exist_ok=True)

        # ── 启动提示 ─────────────────────────────────────────────────────
        print(f"\n🚀 Starting download from {csv_path.name}", flush=True)
        print(f"📂 Images will be saved to: {image_dir.resolve()}", flush=True)
        print(f"⏱️  Timeout per request: {self.timeout}s", flush=True)
        print(f"⏳ Processing... (line numbers below)\n", flush=True)

        results: list[DownloadResult] = []

        with open(csv_path, newline="", encoding=encoding, errors="replace") as f:
            reader    = csv.reader(f)
            headers   = next(reader) if has_header else None
            col_map   = self._build_col_map(headers)

            url_idx   = self._resolve(self.url_col,  col_map, headers, "url_col")
            name_idxs = [
                self._resolve(c, col_map, headers, f"name_cols[{i}]")
                for i, c in enumerate(self.name_cols or [])
            ]

            for line_no, row in enumerate(reader, start=2 if has_header else 1):
                if not row:
                    continue

                # 图片保存到 image_dir
                result = self._process_row(
                    row, line_no, image_dir, url_idx, name_idxs
                )
                result.raw_row = row[:]
                results.append(result)

                # 每个结果打印（已含进度）
                print(result, flush=True)
                if callable(self.on_progress):
                    self.on_progress(result)

                time.sleep(self.delay)

        # 报告直接放在 base_dir 根目录
        self._write_error_report(results, base_dir, headers, csv_path)
        self._print_summary(results, image_dir)
        return results

    def download_url(
        self,
        url:        str,
        output_dir: str | Path,
        filename:   str | None = None,
    ) -> DownloadResult:
        """
        Download a single URL directly (no CSV needed).
        NOTE: For single downloads, this saves directly in output_dir
        (no extra subfolder is created) to maintain simplicity.
        """
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        stem = filename or self._stem_from_url(url)
        return self._fetch_and_save(url, stem, output_dir, line_no=0)

    # ── internals ─────────────────────────────────────────────────────────

    def _process_row(
        self,
        row:       list[str],
        line_no:   int,
        out_dir:   Path,
        url_idx:   int,
        name_idxs: list[int],
    ) -> DownloadResult:

        url = self._cell(row, url_idx).strip()

        if not url:
            if self.skip_missing_url:
                return DownloadResult(line_no, "", url, "skipped",
                                      error="empty URL")
            return DownloadResult(line_no, "", url, "error",
                                  error="URL column is empty")

        if not url.startswith(("http://", "https://")):
            return DownloadResult(line_no, "", url, "error",
                                  error=f"not a URL: {url[:60]}")

        # Build filename stem from name columns (or fall back to URL)
        if name_idxs:
            parts = [self._cell(row, i).strip() for i in name_idxs]
            parts = [self._sanitize(p) for p in parts if p]
            stem  = self.name_sep.join(parts) or self._stem_from_url(url)
        else:
            stem = self._stem_from_url(url)

        return self._fetch_and_save(url, stem, out_dir, line_no)

    def _fetch_and_save(
        self,
        url:     str,
        stem:    str,
        out_dir: Path,
        line_no: int,
    ) -> DownloadResult:
        # ── 请求前打印（方便观察进度） ──────────────────────────────
        # 截断显示 URL，避免过长
        display_url = url[:80] + "..." if len(url) > 80 else url
        print(f"⬇️  [{line_no}] {display_url}", flush=True)

        # 检查是否已存在（除非强制覆盖）
        if not self.overwrite:
            existing = list(out_dir.glob(f"{glob_escape(stem)}.*"))
            if existing:
                fname = existing[0].name
                size  = existing[0].stat().st_size / 1024
                return DownloadResult(line_no, fname, url, "skipped",
                                      size_kb=size)

        try:
            merged_headers = {**self._BASE_HEADERS, **self.extra_headers}
            resp = requests.get(url, headers=merged_headers,
                                timeout=self.timeout, stream=True)
            resp.raise_for_status()

            ext      = self._ext_from_response(resp, url)
            filename = f"{stem}{ext}"
            out_path = out_dir / filename

            with open(out_path, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=65536):
                    fh.write(chunk)

            size_kb = out_path.stat().st_size / 1024
            return DownloadResult(line_no, filename, url, "saved",
                                  size_kb=size_kb)

        except requests.HTTPError as e:
            return DownloadResult(line_no, "", url, "error",
                                  error=f"HTTP {e.response.status_code}: {url[:80]}")
        except Exception as e:
            return DownloadResult(line_no, "", url, "error",
                                  error=f"{type(e).__name__}: {e}")

    # ── column resolution ──────────────────────────────────────────────────

    def _build_col_map(self, headers: list[str] | None) -> dict[str, int]:
        if not headers:
            return {}
        return {h.strip().lower(): i for i, h in enumerate(headers)}

    def _resolve(
        self,
        col:     ColRef,
        col_map: dict[str, int],
        headers: list[str] | None,
        label:   str,
    ) -> int:
        """Resolve a str header name or int index to a concrete column index."""
        if isinstance(col, int):
            return col
        key = col.strip().lower()
        if key in col_map:
            return col_map[key]
        # fuzzy fallback: partial match
        matches = [i for h, i in col_map.items() if key in h or h in key]
        if len(matches) == 1:
            matched = [h for h in col_map if key in h or h in key][0]
            print(f"  ⚠  {label}={col!r} → fuzzy-matched to header {matched!r}", flush=True)
            return matches[0]
        avail = list(col_map.keys()) or ["(no headers)"]
        raise ValueError(
            f"{label}={col!r} not found in CSV headers.\n"
            f"  Available: {avail}\n"
            f"  Tip: pass an integer index if your CSV has no headers."
        )

    # ── helpers ────────────────────────────────────────────────────────────

    @staticmethod
    def _cell(row: list[str], idx: int) -> str:
        try:
            return row[idx]
        except IndexError:
            return ""

    @staticmethod
    def _sanitize(name: str) -> str:
        name = unicodedata.normalize("NFC", name).strip()
        name = re.sub(r'[\\/:*?"<>|\n\r]', "_", name)
        name = re.sub(r"[\s_]+", "_", name)
        return name[:120].strip("_")

    @staticmethod
    def _stem_from_url(url: str) -> str:
        """Extract a clean filename stem from a URL path."""
        path = urlparse(url).path
        base = os.path.basename(path) or "image"
        stem = os.path.splitext(base)[0]
        stem = re.sub(r"[^\w\u4e00-\u9fff\-]", "_", stem)
        return stem[:100] or "image"

    def _ext_from_response(self, resp: requests.Response, url: str) -> str:
        """Derive file extension from Content-Type header, then URL, then default."""
        ct = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
        # content-type → extension
        ct_map = {
            "image/jpeg":    ".jpg",
            "image/jpg":     ".jpg",
            "image/png":     ".png",
            "image/gif":     ".gif",
            "image/webp":    ".webp",
            "image/avif":    ".avif",
            "image/svg+xml": ".svg",
            "image/tiff":    ".tiff",
            "image/bmp":     ".bmp",
        }
        if ct in ct_map:
            return ct_map[ct]
        # fall back to URL path extension
        url_ext = os.path.splitext(urlparse(url).path)[1].lower()
        if url_ext in ct_map.values():
            return url_ext
        # fall back to mimetypes module (skip known bad guesses)
        ext = mimetypes.guess_extension(ct, strict=False)
        if ext and ext not in (".jpe", ".jfif", ".bin", ".ksh"):
            return ext
        return self.default_ext

    @staticmethod
    def _print_summary(results: list[DownloadResult], out_dir: Path) -> None:
        saved   = sum(1 for r in results if r.status == "saved")
        skipped = sum(1 for r in results if r.status == "skipped")
        errors  = sum(1 for r in results if r.status == "error")
        total_kb = sum(r.size_kb for r in results if r.status == "saved")
        print(
            f"\n{'─'*55}\n"
            f"  ✅  {saved} saved ({total_kb/1024:.1f} MB)"
            f"   ⏭  {skipped} skipped"
            f"   ❌  {errors} errors\n"
            f"  📁  {out_dir.resolve()}\n",
            flush=True
        )

    def _write_error_report(
        self,
        results: list[DownloadResult],
        out_dir: Path,          # 根目录（报告存放位置）
        headers: list[str] | None,
        csv_path: Path,
    ) -> None:
        """生成包含所有错误（如404）的CSV报告，保存在 out_dir 根目录下。"""
        errors = [r for r in results if r.status == "error"]
        if not errors:
            return

        today = time.strftime("%Y-%m-%d")
        report_name = f"404_img_url_{today}.csv"
        report_path = out_dir / report_name

        # 确定输出列名
        if headers is not None:
            fieldnames = headers + ["error_message"]
        else:
            max_cols = max((len(r.raw_row) for r in errors), default=0)
            fieldnames = [f"col{i}" for i in range(max_cols)] + ["error_message"]

        with open(report_path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(fieldnames)

            for r in errors:
                row_data = r.raw_row[:]
                if len(row_data) < len(fieldnames) - 1:
                    row_data.extend([""] * (len(fieldnames) - 1 - len(row_data)))
                row_data.append(f"{r.error} (URL: {r.url})")
                writer.writerow(row_data)

        print(f"  📄  Error report saved: {report_path}", flush=True)


# ── tiny helper needed for glob ───────────────────────────────────────────────
def glob_escape(s: str) -> str:
    """Escape glob special chars in a stem so Path.glob() treats it literally."""
    return re.sub(r"([\[\]*?])", r"[\1]", s)


# ── CLI ───────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Download images from a CSV file."
    )
    parser.add_argument("csv",         help="Path to CSV file")
    parser.add_argument("--url-col",   default="image_url",
                        help="Header name or 0-based column index for image URL")
    parser.add_argument("--name-cols", nargs="+", default=None,
                        help="Header names/indices to build filename (e.g. year title)")
    parser.add_argument("--sep",       default="_",
                        help="Separator between name parts (default: _)")
    parser.add_argument("--out",       default="downloaded_images",
                        help="Output folder (root)")
    parser.add_argument("--no-header", action="store_true",
                        help="CSV has no header row")
    parser.add_argument("--overwrite", action="store_true",
                        help="Re-download existing files")
    parser.add_argument("--delay",     type=float, default=0.2,
                        help="Delay between requests in seconds (default: 0.2)")
    parser.add_argument("--timeout",   type=int, default=10,
                        help="HTTP request timeout in seconds (default: 10)")
    parser.add_argument("--referer",   default="",
                        help="Custom Referer header")
    args = parser.parse_args()

    # Coerce numeric strings to int for headerless CSVs
    def coerce(v: str) -> ColRef:
        return int(v) if v.isdigit() else v

    dl = ImageDownloader(
        url_col       = coerce(args.url_col),
        name_cols     = [coerce(c) for c in args.name_cols] if args.name_cols else None,
        name_sep      = args.sep,
        overwrite     = args.overwrite,
        delay         = args.delay,
        timeout       = args.timeout,
        extra_headers = {"Referer": args.referer} if args.referer else {},
    )
    dl.run(args.csv, output_dir=args.out, has_header=not args.no_header)