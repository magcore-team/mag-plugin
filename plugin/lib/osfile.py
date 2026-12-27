"""Файлы на Windows, macOS и Linux: блокировка между процессами и замена файла, который ещё открыт."""
import os
import time

WINDOWS = os.name == "nt"
if WINDOWS:
    import ctypes
    from ctypes import wintypes
    import errno
    import msvcrt
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
else:
    import fcntl

NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def lock(fd, wait=True):
    """Блокировка держится, пока открыт fd, и снимается с концом процесса. Занято при wait=False — OSError."""
    if not WINDOWS:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        return
    while True:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            return msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as error:
            if not wait or error.errno not in (errno.EACCES, errno.EDEADLK):
                raise
        time.sleep(0.1)


def open_own(path, new=False, mode=0o600):
    """Файл для чтения и записи, не по ссылке. new — только создать. Пока он открыт, его можно переименовать и удалить:
    обычное открытие в Windows это запрещает."""
    if not WINDOWS:
        return os.fdopen(os.open(path, os.O_RDWR | NOFOLLOW | (os.O_CREAT | os.O_EXCL if new else 0), mode), "r+b")
    # GENERIC_READ | GENERIC_WRITE; FILE_SHARE_READ | WRITE | DELETE; CREATE_NEW или OPEN_EXISTING; NORMAL | OPEN_REPARSE_POINT
    handle = kernel.CreateFileW(str(path), 0xC0000000, 7, None, 1 if new else 3, 0x00200080, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    return os.fdopen(msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY), "r+b")


def changed(path):
    """Время последнего изменения файла, которое не подделать через utime. st_ctime в Windows — время создания."""
    if not WINDOWS:
        return os.stat(path).st_ctime_ns
    info = (ctypes.c_int64 * 5)()  # FILE_BASIC_INFO: создание, чтение, запись, изменение, атрибуты
    with open(path, "rb") as f:
        if not kernel.GetFileInformationByHandleEx(msvcrt.get_osfhandle(f.fileno()), 0, info, ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
    return info[3]


def steady(action):
    """Пока файл читает или заменяет соседний процесс, Windows ненадолго отказывает в доступе к нему."""
    for _ in range(40 if WINDOWS else 0):
        try:
            return action()
        except PermissionError:
            time.sleep(0.05)
    return action()
