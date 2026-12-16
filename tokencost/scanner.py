"""平行解析紀錄檔，並做跨檔去重。"""

from __future__ import annotations

import os
from collections.abc import Iterable
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field

from .adapters import parse_job
from .cache import ParseCache, stamp
from .discovery import LogFile
from .usage import FileResult, Usage, merge_max

# 檔案少於這個數量時不值得開行程池（Windows 開行程的成本很高）
PARALLEL_MIN_FILES = 8
MAX_DEFAULT_JOBS = 8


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
    duplicates: int = 0


def parse_files(files: list[LogFile], jobs: int) -> list[FileResult]:
    """解析所有檔案。大檔先排，讓各行程的工作量平均；開行程池失敗時改成單一行程。"""
    ordered = sorted(files, key=lambda f: (-f.size, f.path))
    work = [(f.adapter, f.path) for f in ordered]
    workers = min(jobs, len(work))
    if workers > 1 and len(work) >= PARALLEL_MIN_FILES:
        try:
            with ProcessPoolExecutor(max_workers=workers) as ex:
                return list(ex.map(parse_job, work, chunksize=4))
        except (OSError, BrokenProcessPool):
            pass  # 例如受限環境不允許開子行程：改成單一行程照樣跑完
    return [parse_job(job) for job in work]


def merge_results(results: Iterable[FileResult]) -> ScanResult:
    """彙整各檔結果，並以 key（例如 Claude 的 message.id + requestId）跨檔去重。"""
    out = ScanResult()
    merged: dict[str, Usage] = {}
    usages = out.usages
    for r in results:
        if r.unrecognized:
            out.unrecognized.append(r.path)
            continue
        out.files_scanned += 1
        out.files_by_source[r.source] = out.files_by_source.get(r.source, 0) + 1
        out.duplicates += r.duplicates
        if r.bad_lines:
            out.bad_lines += r.bad_lines
            out.bad_line_files.append((r.path, r.bad_lines))
        if r.error:
            out.file_errors.append((r.path, r.error))
        for rec in r.records:
            key = rec.key
            if key is None:
                usages.append(rec)
                continue
            prev = merged.get(key)
            if prev is None:
                merged[key] = rec
            else:
                # 續接或分叉的 session 會把整段歷史複製到另一個檔案
                out.duplicates += 1
                merged[key] = merge_max(prev, rec)
    usages.extend(merged.values())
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
