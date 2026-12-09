"""Portable download names and exclusive creation for local files."""

import os
import re
from pathlib import Path


def sanitize_filename(name: str, fallback: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name or "").strip(" .") or fallback
    stem = cleaned.split(".", 1)[0].rstrip().upper()
    if re.fullmatch(r"CON|PRN|AUX|NUL|(?:COM|LPT)[1-9¹²³]", stem):
        return "_" + cleaned
    return cleaned


def _open_windows_exclusive(path: str, flags: int) -> int:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel.CreateFileW
    create_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create_file.restype = wintypes.HANDLE
    generic_write, share_read_write = 0x40000000, 3
    create_new, open_reparse_point = 1, 0x00200000
    handle = create_file(path, generic_write, share_read_write, None, create_new, open_reparse_point, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return msvcrt.open_osfhandle(handle, (flags & os.O_BINARY) | os.O_NOINHERIT)
    except BaseException:
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle(handle)
        Path(path).unlink(missing_ok=True)
        raise


def open_exclusive_binary(path: Path):
    """Create a binary file exclusively, treating a dangling symlink as an existing name."""
    if os.name == "nt":
        return open(path, "xb", opener=_open_windows_exclusive)
    return open(path, "xb")
