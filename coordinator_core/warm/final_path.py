"""Windows: `ntpath`'s final-path lookup without the mount manager.

`os.path.realpath` and `Path.resolve` ask `GetFinalPathNameByHandleW` for the drive-letter form, which waits on the
system-wide mount manager: it was seen to block for up to 3.5 s on every drive at once, holding every guard worker.
The device-name form never waited. This asks for that form and puts the letter back itself."""

from __future__ import annotations

import sys

_VOLUME_NAME_NT = 2
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_PATH_CHARS = 32768
_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _is_share(path: str) -> bool:
    start = path[:8].replace("/", "\\").upper()
    return start == "\\\\?\\UNC\\" or (start[:2] == "\\\\" and start[2:4] not in ("?\\", ".\\"))


def install() -> bool:
    """Replace `ntpath._getfinalpathname` in this process. False where there is nothing to replace."""
    if sys.platform != "win32":
        return False
    import ntpath

    original = getattr(ntpath, "_getfinalpathname", None)
    if original is None or getattr(original, "without_mount_manager", False):
        return False
    ntpath._getfinalpathname = _build(original)
    return True


def _build(original):
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32")
    create = kernel32.CreateFileW
    create.restype = wintypes.HANDLE
    create.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    close = kernel32.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    final_name = kernel32.GetFinalPathNameByHandleW
    final_name.restype = wintypes.DWORD
    final_name.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    query_device = kernel32.QueryDosDeviceW
    query_device.restype = wintypes.DWORD
    query_device.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    logical_drives = kernel32.GetLogicalDrives
    logical_drives.restype = wintypes.DWORD
    invalid = wintypes.HANDLE(-1).value

    def letter_of(device: str) -> str | None:
        # Never remembered: a stick can come back under another device, or gain a second letter.
        buffer = ctypes.create_unicode_buffer(1024)
        present = logical_drives()
        found = [c for i, c in enumerate(_LETTERS) if present >> i & 1 and query_device(f"{c}:", buffer, 1024) and buffer.value == device]
        return f"{found[0]}:" if len(found) == 1 else None

    def device_form(path: str) -> str | None:
        handle = create(path, 0, 0, None, _OPEN_EXISTING, _FILE_FLAG_BACKUP_SEMANTICS, None)
        if handle in (None, invalid):
            return None
        try:
            buffer = ctypes.create_unicode_buffer(_PATH_CHARS)
            length = final_name(handle, buffer, _PATH_CHARS, _VOLUME_NAME_NT)
            return buffer.value if 0 < length < _PATH_CHARS else None
        finally:
            close(handle)

    def _getfinalpathname(path):
        # `CreateFileW` would cut the name at a NUL and answer for another file.
        # A share goes straight on: opening it here too would wait twice on a host that is gone.
        if isinstance(path, str) and "\0" not in path and not _is_share(path):
            name = device_form(path)
            parts = name.split("\\", 3) if name else []
            if len(parts) == 4 and parts[1] == "Device" and parts[2].startswith("HarddiskVolume"):
                letter = letter_of("\\".join(parts[:3]))
                if letter is not None:
                    return f"\\\\?\\{letter}\\{parts[3]}"
        return original(path)

    _getfinalpathname.without_mount_manager = True
    return _getfinalpathname
