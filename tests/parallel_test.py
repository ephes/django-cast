import pytest

from cast.parallel import run_parallel


def test_results_keep_the_order_of_the_items():
    assert run_parallel(lambda number: number * 2, range(20)) == list(range(0, 40, 2))
    assert run_parallel(str, []) == []


def test_the_caller_sees_the_error_and_not_what_was_cancelled_because_of_it():
    """An error that comes at once can overtake calls that were queued earlier."""

    def fail_at_second(number):
        if number == 1:
            raise OSError("full")

    for _ in range(2000):
        with pytest.raises(OSError, match="full"):
            run_parallel(fail_at_second, range(6))
