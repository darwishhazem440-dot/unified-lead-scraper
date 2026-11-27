"""Deduplicate CSV files while preserving header and first-seen row order."""

import argparse
import csv
import os
import re
import sys
import tempfile
import unicodedata

_PLAIN_NUMBER_RE = re.compile(r"^[+-]?[0-9]+([.][0-9]+)?$")
_FORMULA_PREFIXES = ("=", "+", "-", "@")


def escape_cell(value: str) -> str:
    """Escape spreadsheet formula prefixes unless the cell is a plain number."""
    detection = unicodedata.normalize("NFKC", value).lstrip()
    if (
        value.startswith(("\t", "\r")) or detection.startswith(_FORMULA_PREFIXES)
    ) and not _PLAIN_NUMBER_RE.fullmatch(detection):
        return f"'{value}"
    return value


def build_parser() -> argparse.ArgumentParser:
    """Create and return the command-line argument parser."""
    parser = argparse.ArgumentParser(
        prog="csv_dedupe.py",
        description="Remove duplicate rows from a CSV file while preserving order.",
    )
    parser.add_argument(
        "input",
        metavar="INPUT",
        help="Path to the input CSV file.",
    )
    parser.add_argument(
        "-o",
        "--output",
        required=True,
        metavar="OUTPUT",
        help="Path to the output CSV file.",
    )
    parser.add_argument(
        "--key",
        default=None,
        metavar="COL[,COL...]",
        help="Comma-separated column names to use as the deduplication key.",
    )
    parser.add_argument(
        "--ignore-case",
        action="store_true",
        help="Compare cell values case-insensitively.",
    )
    parser.add_argument(
        "--strip",
        action="store_true",
        help="Strip leading and trailing whitespace when comparing cell values.",
    )
    return parser


def is_same_file(input_path: str, output_path: str) -> bool:
    """Return True if input_path and output_path refer to the same file."""
    resolved_in = os.path.normcase(os.path.realpath(os.path.abspath(input_path)))
    resolved_out = os.path.normcase(os.path.realpath(os.path.abspath(output_path)))
    if resolved_in == resolved_out:
        return True
    if os.path.exists(input_path) and os.path.exists(output_path):
        try:
            if os.path.samefile(input_path, output_path):
                return True
        except OSError:
            pass
    return False


def resolve_key_indices(header: list[str], key_arg: str | None) -> list[int] | None:
    """Resolve comma-separated key column names to header indices."""
    if key_arg is None:
        return None
    columns = key_arg.split(",")
    indices: list[int] = []
    for col in columns:
        if col in header:
            indices.append(header.index(col))
        elif col.strip() in header:
            indices.append(header.index(col.strip()))
        else:
            raise ValueError(f"unknown key column: {col.strip() or col}")
    return indices


def normalize_cell(value: str, *, ignore_case: bool, strip: bool) -> str:
    """Normalize a single cell value for comparison."""
    if strip:
        value = value.strip()
    if ignore_case:
        value = value.lower()
    return value


def make_row_key(
    row: list[str],
    key_indices: list[int] | None,
    *,
    ignore_case: bool,
    strip: bool,
) -> tuple[str, ...]:
    """Build the comparison key tuple for a CSV row."""
    if key_indices is None:
        return tuple(
            normalize_cell(cell, ignore_case=ignore_case, strip=strip)
            for cell in row
        )
    return tuple(
        normalize_cell(
            row[idx] if idx < len(row) else "",
            ignore_case=ignore_case,
            strip=strip,
        )
        for idx in key_indices
    )


def dedupe_rows(
    rows: list[list[str]],
    key_indices: list[int] | None,
    *,
    ignore_case: bool,
    strip: bool,
) -> tuple[list[list[str]], int]:
    """Return unique rows in original order and the count of removed duplicates."""
    seen: set[tuple[str, ...]] = set()
    kept: list[list[str]] = []
    removed = 0
    for row in rows:
        key = make_row_key(
            row,
            key_indices,
            ignore_case=ignore_case,
            strip=strip,
        )
        if key in seen:
            removed += 1
        else:
            seen.add(key)
            kept.append(row)
    return kept, removed


def main(argv: list[str] | None = None) -> int:
    """Run the CSV deduplication CLI and return the process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if not os.path.exists(args.input) or not os.path.isfile(args.input):
        print(f"error: input file does not exist: {args.input}", file=sys.stderr)
        return 2

    if is_same_file(args.input, args.output):
        print(
            "error: output path must not be the same file as input path",
            file=sys.stderr,
        )
        return 2

    try:
        with open(args.input, mode="r", encoding="utf-8-sig", newline="") as infile:
            reader = csv.reader(infile)
            header = next(reader, None)
            if not header:
                print("error: input CSV file is empty (no header)", file=sys.stderr)
                return 2
            rows = list(reader)
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        if isinstance(exc, UnicodeDecodeError):
            print(f"error: input file is not UTF-8: {exc}", file=sys.stderr)
        else:
            print(f"error: failed to read input file: {exc}", file=sys.stderr)
        return 2

    try:
        key_indices = resolve_key_indices(header, args.key)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    kept_rows, removed_count = dedupe_rows(
        rows,
        key_indices,
        ignore_case=args.ignore_case,
        strip=args.strip,
    )

    tmp_path: str | None = None
    try:
        out_dir = os.path.dirname(os.path.abspath(args.output)) or "."
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            delete=False,
            dir=out_dir,
            suffix=".tmp",
        ) as outfile:
            tmp_path = outfile.name
            writer = csv.writer(outfile)
            writer.writerow([escape_cell(cell) for cell in header])
            writer.writerows(
                [escape_cell(cell) for cell in row] for row in kept_rows
            )
        os.replace(tmp_path, args.output)
    except (OSError, csv.Error) as exc:
        if tmp_path is not None:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        print(f"error: failed to write output file: {exc}", file=sys.stderr)
        return 2
    except BaseException:
        if tmp_path is not None:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise

    print(f"removed {removed_count} duplicate rows", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
