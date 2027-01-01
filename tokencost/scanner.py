"""平行解析紀錄檔，並做跨檔去重。

解析在子行程裡進行。某個檔案讓子行程死掉（記憶體不足、被系統或防毒軟體中止）時，只有那個檔案記為錯誤：
還沒完成的檔案改成「一個行程一次只處理一個檔案」重跑，行程死掉就知道是哪一個檔案造成的。
不會改在主行程重跑——那樣會讓同一個檔案把整個 tokencost 也弄死。
"""

from __future__ import annotations

import os
import queue
import threading
from collections.abc import Iterable, Sequence
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field

from .adapters import parse_job
from .adapters.base import is_empty
from .adapters.codex import event_prefix
from .cache import ParseCache, stamp
from .discovery import LogFile
from .usage import FileResult, Usage, merge_max

# 檔案少於這個數量時不值得開行程池（Windows 開行程的成本很高）
PARALLEL_MIN_FILES = 8
MAX_DEFAULT_JOBS = 8
CHUNK = 4  # 一次交給子行程幾個檔案
KILLED = "解析這個檔案的行程被中止（可能是記憶體不足），內容沒有計入"
Job = tuple[str, str]  # (解析器名稱, 路徑)


def default_jobs() -> int:
    return max(1, min(os.cpu_count() or 1, MAX_DEFAULT_JOBS))


@dataclass
class ScanResult:
    usages: list[Usage] = field(default_factory=list)
    files_scanned: int = 0
    files_by_source: dict[str, int] = field(default_factory=dict)
    bad_lines: int = 0
    # (路徑, 壞行數)，壞行最多的排前面
    bad_line_files: list[tuple[str, int]] = field(default_factory=list)
    # (路徑, 錯誤訊息)
    file_errors: list[tuple[str, str]] = field(default_factory=list)
    # 自動偵測認不出格式的檔案
    unrecognized: list[str] = field(default_factory=list)
    missing_parents: set[str] = field(default_factory=set)  # 分叉來源的 session，這次沒有掃描到它的檔案
    # 有問題但不影響這次金額的檔案：空檔案，以及統計範圍開始之前就沒再動過的檔案
    harmless: set[str] = field(default_factory=set)
    duplicates: int = 0
    # 有發生、但紀錄沒有留下用量的請求數（Claude Code 的對話壓縮）
    unmetered: int = 0
    # 紀錄沒有時間、改用檔案修改時間的筆數
    undated: int = 0


def parse_files(files: list[LogFile], jobs: int) -> list[FileResult]:
    """解析所有檔案。大檔先排，讓各行程的工作量平均；環境不允許開子行程時改成單一行程。"""
    ordered = sorted(files, key=lambda f: (-f.size, f.path))
    work = [(f.adapter, f.path) for f in ordered]
    workers = min(jobs, len(work))
    if workers <= 1 or len(work) < PARALLEL_MIN_FILES:
        return [parse_job(job) for job in work]
    done, left = _parse_in_pool(work, workers)
    if left:
        if can_spawn():
            done.update(_parse_isolated(left, workers))
        else:  # 例如受限環境不允許開子行程：在主行程照樣跑完
            done.update((job, parse_job(job)) for job in left)
    return [done[job] for job in work]


def _parse_in_pool(work: Sequence[Job], workers: int) -> tuple[dict[Job, FileResult], list[Job]]:
    """用行程池解析。回傳（完成的結果, 行程池中斷而沒有完成的檔案）。"""
    done: dict[Job, FileResult] = {}
    chunks = [work[i : i + CHUNK] for i in range(0, len(work), CHUNK)]
    try:
        with ProcessPoolExecutor(max_workers=workers) as ex:
            futures = [ex.submit(_parse_chunk, chunk) for chunk in chunks]
            for chunk, future in zip(chunks, futures, strict=True):
                try:
                    done.update(zip(chunk, future.result(), strict=True))
                except BrokenProcessPool:
                    continue  # 其他已經完成的結果還拿得到
    except (OSError, BrokenProcessPool):
        pass
    return done, [job for job in work if job not in done]


def _parse_chunk(chunk: Sequence[Job]) -> list[FileResult]:
    return [parse_job(job) for job in chunk]


def can_spawn() -> bool:
    """這個環境能不能開子行程：用一個什麼都不做的工作試一次。"""
    try:
        with ProcessPoolExecutor(max_workers=1) as ex:
            return ex.submit(_parse_chunk, []).result() == []
    except (OSError, BrokenProcessPool):
        return False


def _parse_isolated(work: Sequence[Job], workers: int) -> dict[Job, FileResult]:
    """每個行程一次只處理一個檔案；行程死掉時，把那個檔案記為錯誤，換一個新的行程繼續。"""
    todo: queue.SimpleQueue[Job] = queue.SimpleQueue()
    for job in work:
        todo.put(job)
    done: dict[Job, FileResult] = {}

    def run() -> None:
        pool: ProcessPoolExecutor | None = None
        try:
            while True:
                try:
                    job = todo.get_nowait()
                except queue.Empty:
                    return
                try:
                    pool = pool or ProcessPoolExecutor(max_workers=1)
                    done[job] = pool.submit(parse_job, job).result()
                except (OSError, BrokenProcessPool):
                    done[job] = FileResult(job[1], job[0], error=KILLED)
                    if pool is not None:
                        pool.shutdown(wait=False, cancel_futures=True)
                    pool = None
        finally:
            if pool is not None:
                pool.shutdown()

    threads = [threading.Thread(target=run, daemon=True) for _ in range(min(workers, len(work)))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return done


def _root_sessions(results: Iterable[FileResult]) -> dict[str, str]:
    """分叉出來的 session → 最早的來源 session。來源的檔案已經不在時，用找得到的最上層。"""
    parents = {r.session_id: r.parent_id for r in results if r.session_id and r.parent_id}
    roots: dict[str, str] = {}
    for session in parents:
        root, visited = session, {session}
        while (parent := parents.get(root)) and parent not in visited:
            visited.add(parent)
            root = parent
        if root != session:
            roots[session] = root
    return roots


def merge_results(results: Iterable[FileResult]) -> ScanResult:
    """彙整各檔結果，並以 key（例如 Claude 的 message.id + requestId）跨檔去重。

    同一筆出現在好幾個檔案時，保留時間最早的那一筆：分叉的 Codex session 會把複製過去的歷史改成分叉當下的時間。
    """
    out = ScanResult()
    merged: dict[str, Usage] = {}
    usages = out.usages
    unmetered: set[str] = set()
    results = list(results)
    roots = _root_sessions(results)
    out.missing_parents = {r.parent_id for r in results if r.parent_id} - {r.session_id for r in results}
    for r in results:
        if r.unrecognized:
            out.unrecognized.append(r.path)
            if is_empty(r.path):
                out.harmless.add(r.path)
            continue
        out.files_scanned += 1
        out.files_by_source[r.source] = out.files_by_source.get(r.source, 0) + 1
        out.duplicates += r.duplicates
        out.undated += r.undated
        unmetered.update(r.unmetered)
        if r.bad_lines:
            out.bad_lines += r.bad_lines
            out.bad_line_files.append((r.path, r.bad_lines))
        if r.error:
            out.file_errors.append((r.path, r.error))
        own, shared = "", ""
        if r.session_id in roots:
            own, shared = event_prefix(r.session_id), event_prefix(roots[r.session_id])
        for rec in r.records:
            key = rec.key
            if key is None:
                usages.append(rec)
                continue
            if own and key.startswith(own):
                key = shared + key[len(own) :]
            prev = merged.get(key)
            if prev is None:
                merged[key] = rec
            else:
                # 續接或分叉的 session 會把整段歷史複製到另一個檔案
                out.duplicates += 1
                merged[key] = merge_max(prev, rec) if prev.ts <= rec.ts else merge_max(rec, prev)
    usages.extend(merged.values())
    out.unmetered = len(unmetered)
    out.bad_line_files.sort(key=lambda x: (-x[1], x[0]))
    out.file_errors.sort()
    out.unrecognized.sort()
    return out


def scan(files: list[LogFile], jobs: int, cache: ParseCache | None = None, persist: bool = True) -> ScanResult:
    """解析所有檔案並去重。有快取時，沒有變動的檔案直接沿用上次的解析結果。

    persist=False 時只更新記憶體裡的快取、不寫檔（watch 每次輪詢都會用到，結束時才存一次）。
    """
    if cache is None or not cache.enabled:
        return merge_results(parse_files(files, jobs))
    order = {f.path: i for i, f in enumerate(sorted(files, key=lambda f: (-f.size, f.path)))}
    results: list[FileResult] = []
    todo: list[LogFile] = []
    stamps: dict[str, tuple[int, int] | None] = {}
    for f in files:
        hit = cache.get(f.adapter, f.path)
        if hit is not None:
            results.append(hit)
        else:
            stamps[f.path] = stamp(f.path)  # 解析「之前」記下，解析途中被改寫的檔案下次會重新解析
            todo.append(f)
    adapters = {f.path: f.adapter for f in todo}
    for r in parse_files(todo, jobs):
        cache.put(adapters[r.path], r.path, stamps[r.path], r)
        results.append(r)
    if persist:
        cache.save()
    # 和不用快取時同樣的順序（大檔優先），去重時保留的那一筆才會一致
    results.sort(key=lambda r: order.get(r.path, len(order)))
    return merge_results(results)
