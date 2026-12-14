"""Payslip PDFs are read in a child process with a ceiling on memory and time.

pdfminer inflates a PDF's streams with no limit, so a 1 MB file can decode to
gigabytes and take the whole container with it. In a child process, with
RLIMIT_AS and RLIMIT_CPU set, the worst a PDF can do is fail to read; the app
keeps running. One worker, reused, so a batch of payslips pays for starting
it once.
"""

from __future__ import annotations

import atexit
import concurrent.futures as cf
import multiprocessing
import resource
import threading

from fiscus.domain import payslip, pdftext
from fiscus.domain.uploads import ImportError_

# Address space for the child: pdfminer and a real payslip use well under
# 200 MB; a decompression bomb runs into this and fails.
MAX_MEMORY = 1024 * 2**20
# CPU seconds one PDF may use; a hundred pages take a few.
MAX_CPU_SECONDS = 30
# Wall clock, for a child that is stuck rather than busy.
TIMEOUT_SECONDS = 60
TASKS_PER_CHILD = 50

_lock = threading.Lock()
_pool: cf.ProcessPoolExecutor | None = None


def _limit_memory(max_memory: int) -> None:
    resource.setrlimit(resource.RLIMIT_AS, (max_memory, max_memory))


def _read_in_child(data: bytes, cpu_seconds: int) -> payslip.ReadPayslip | str:
    # RLIMIT_CPU counts the process's whole life, so each PDF gets its
    # allowance on top of what the worker has used already. Past it the
    # kernel ends the child (SIGXCPU) and the parent sees a broken pool.
    usage = resource.getrusage(resource.RUSAGE_SELF)
    used = int(usage.ru_utime + usage.ru_stime) + 1
    _soft, hard = resource.getrlimit(resource.RLIMIT_CPU)
    soft = used + cpu_seconds
    if hard != resource.RLIM_INFINITY:
        soft = min(soft, hard)
    resource.setrlimit(resource.RLIMIT_CPU, (soft, hard))
    try:
        return payslip.read(data)
    except ImportError_ as exc:
        return str(exc)
    except MemoryError:
        return pdftext.TOO_BIG


def _executor() -> cf.ProcessPoolExecutor:
    global _pool
    with _lock:
        if _pool is None:
            _pool = cf.ProcessPoolExecutor(
                max_workers=1,
                mp_context=multiprocessing.get_context('spawn'),
                initializer=_limit_memory,
                initargs=(MAX_MEMORY,),
                max_tasks_per_child=TASKS_PER_CHILD,
            )
        return _pool


def _discard(pool: cf.ProcessPoolExecutor) -> None:
    global _pool
    with _lock:
        if _pool is pool:
            _pool = None
    for proc in list(getattr(pool, '_processes', {}).values()):
        proc.kill()
    pool.shutdown(wait=False, cancel_futures=True)


def read(data: bytes) -> payslip.ReadPayslip:
    """Read a payslip PDF. Raises ImportError_ with a message for a person.

    Blocks; call it off the event loop.
    """
    if not pdftext.is_pdf(data):
        raise ImportError_('That is not a PDF. Upload the payslip as a PDF.')
    pool = _executor()
    try:
        result = pool.submit(_read_in_child, data, MAX_CPU_SECONDS).result(timeout=TIMEOUT_SECONDS)
    except (cf.process.BrokenProcessPool, cf.TimeoutError) as exc:
        _discard(pool)
        raise ImportError_(pdftext.TOO_BIG) from exc
    if isinstance(result, str):
        raise ImportError_(result)
    return result


def shutdown() -> None:
    """Stop the worker, when the app stops."""
    global _pool
    with _lock:
        pool, _pool = _pool, None
    if pool is not None:
        pool.shutdown(wait=True, cancel_futures=True)


# Also on exit without the app's shutdown (the CLI, tests), so the worker is
# not left to the interpreter's teardown.
atexit.register(shutdown)
