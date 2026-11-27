"""Safe subprocess wrapper around `obscura.exe fetch <url> --dump html`."""

from pathlib import Path
import subprocess

import lead_schema as ls


def build_command(exe, url: str) -> list[str]:
    """Build the argument list for Obscura HTML dump without stealth or server flags."""
    if not ls.is_http_url(url):
        raise ValueError(f"invalid http(s) URL: {url!r}")
    return [str(exe), "fetch", url, "--dump", "html"]


def make_obscura_fetch(
    exe,
    *,
    check_url=None,
    run=subprocess.run,
    timeout: int | float = 45,
    max_chars: int = 300_000,
):
    """Create a fetch(url) function that renders HTML via a local obscura binary."""
    exe_path = Path(exe)
    if not exe_path.is_file():
        raise FileNotFoundError(f"obscura executable not found: {exe_path}")

    def fetch(url: str) -> str:
        cmd = build_command(exe_path, url)
        if check_url is not None:
            check_url(url)
        try:
            proc = run(
                cmd,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
                shell=False,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise OSError(f"obscura timed out after {timeout} s") from error

        if proc.returncode != 0:
            raw_err = proc.stderr or b""
            err_text = (
                raw_err.decode("utf-8", "replace")
                if isinstance(raw_err, (bytes, bytearray))
                else str(raw_err)
            )[:200]
            raise OSError(f"obscura exited {proc.returncode}: {err_text}")

        raw_out = proc.stdout or b""
        out_text = (
            raw_out.decode("utf-8", "replace")
            if isinstance(raw_out, (bytes, bytearray))
            else str(raw_out)
        )
        start = out_text.find("<")
        if start < 0:
            raise OSError("obscura returned no html")
        return out_text[start : start + max_chars]

    return fetch
