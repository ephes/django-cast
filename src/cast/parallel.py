"""Wait for several downloads or uploads at the same time.

Only for work that waits for other machines and does not touch the database: every thread would open a
connection of its own to it.
"""

from collections.abc import Callable, Iterable
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from typing import TypeVar

Item = TypeVar("Item")
Result = TypeVar("Result")

# The threads stay, because the client of an object storage is made once per thread, which costs time and memory.
_threads = ThreadPoolExecutor(max_workers=4, thread_name_prefix="cast-transfer")


def run_parallel(function: Callable[[Item], Result], items: Iterable[Item]) -> list[Result]:
    """Call the function with each item and return the results in the same order.

    After an error nothing new begins. The error is raised once the calls that had begun are over, so that the
    caller can clean up after all of them.
    """
    items = list(items)
    if len(items) == 1:
        return [function(items[0])]
    futures = [_threads.submit(function, item) for item in items]
    try:
        wait(futures, return_when=FIRST_EXCEPTION)
    finally:
        for future in futures:
            future.cancel()
        wait(futures)
    for future in futures:
        if not future.cancelled():
            future.result()  # Raise the error itself, not that another call was cancelled because of it.
    return [future.result() for future in futures]
