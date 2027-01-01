"""寫出結果檔：先寫到同一個資料夾的暫存檔，寫完再一次換上去。

排程與其他程式讀到的一定是完整的檔案：寫到一半被中止、磁碟滿了，原本的檔案都還在。
"""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO

TMP_PREFIX = ".tokencost-"
REPLACE_WAITS = (0.01, 0.02, 0.05, 0.1, 0.2, 0.3, 0.5, 0.8)  # 換檔被拒絕時，每次重試前等幾秒


def _is_special(path: str) -> bool:
    """裝置、管線等不是一般檔案的目標（例如 /dev/stdout、NUL）：只能直接寫，不能換掉。"""
    try:
        return not stat.S_ISREG(os.stat(path).st_mode)
    except OSError:
        return os.name == "nt" and os.path.basename(path).upper() in ("NUL", "CON")


def _match_mode(tmp: str, target: str) -> None:
    """暫存檔預設只有自己讀得到；換上去之前改成和原本的檔案、或一般新檔案相同的權限。"""
    if os.name == "nt":
        return
    if os.path.exists(target):
        shutil.copymode(target, tmp)
        return
    umask = os.umask(0)
    os.umask(umask)
    os.chmod(tmp, 0o666 & ~umask)


def _replace(tmp: str, target: str) -> None:
    """把暫存檔換上去。Windows 上別的程式正開著目標檔案時會被拒絕，通常一下子就關了，所以稍後再試。"""
    for wait in REPLACE_WAITS if os.name == "nt" else ():
        try:
            os.replace(tmp, target)
            return
        except PermissionError:
            time.sleep(wait)
    os.replace(tmp, target)


@contextmanager
def open_atomic(path: str | Path, *, encoding: str = "utf-8", newline: str = "\n") -> Iterator[IO[str]]:
    """開一個文字檔來寫；正常結束才會取代目標檔案。寫不進去時丟出 OSError，目標檔案不變。"""
    target = os.path.realpath(path)  # 目標是符號連結時，換掉它指向的檔案，不是連結本身
    if _is_special(target):
        with open(target, "w", encoding=encoding, newline=newline) as fh:
            yield fh
        return
    fd, tmp = tempfile.mkstemp(prefix=TMP_PREFIX, suffix=".tmp", dir=os.path.dirname(target) or ".")
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline=newline) as fh:
            yield fh
        _match_mode(tmp, target)
        _replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def write_atomic(path: str | Path, text: str) -> None:
    with open_atomic(path) as fh:
        fh.write(text)
