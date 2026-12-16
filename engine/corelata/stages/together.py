"""Model calls a stage makes together (CRL-170, CRL-228): the digest chunks, the verifier's
claims and the likelihood probe's samples are independent of each other, so they are requested
at once, at most the role backend's `max_concurrency` at a time, and read back in the order a
run makes them one after another."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence

from corelata.llm.agent import AgentRunner, CallLog
from corelata.stages.context import StageContext

type Call[T] = Callable[[AgentRunner], Awaitable[T]]


async def calls_in_order[T](
    ctx: StageContext, model_key: str, calls: Sequence[Call[T]]
) -> list[asyncio.Task[T]]:
    """Each of `calls`, given a runner of the run's, run together with the others, at most the
    `model_key` backend's `max_concurrency` at a time (each holds its slot through its retries and
    its repair turn). Each records its calls into its own log; those records and prompt sizes
    (CRL-239) join the run's log in the order of `calls`, so the trace and the usage are those of
    one call at a time whatever order the replies arrive in. A call that fails cancels the others,
    and those not yet sent end cancelled without being sent. Returns, once every call has ended,
    their tasks in the order of `calls`: each has a result, an error or was cancelled
    (`first_failure`). Cancelling the caller cancels every outstanding call and is raised once they
    have all ended, their records still in the run's log."""
    model = ctx.cfg.models[model_key]
    slots = asyncio.Semaphore(ctx.cfg.backends[model.backend].max_concurrency)
    logs = [CallLog(store_io=ctx.runner.log.store_io) for _ in calls]
    failed = False

    async def request(i: int) -> T:
        nonlocal failed
        async with slots:
            if failed:  # a call failed while this one waited for its slot: it is never sent
                raise asyncio.CancelledError
            try:
                return await calls[i](ctx.runner.with_log(logs[i]))
            except Exception:
                failed = True
                raise

    # Not a TaskGroup: on Python 3.12 a group whose child fails leaves this task's cancel count
    # raised, and a cancel of this task that comes while the group ends is lost to the child's
    # error, which the stage would then retry
    tasks = [asyncio.create_task(request(i)) for i in range(len(calls))]
    try:
        if tasks:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
    finally:
        try:
            await settle(tasks)
        finally:
            for log in logs:  # records and prompt sizes (CRL-239), in order
                ctx.runner.log.merge(log)
    return tasks


async def settle[T](tasks: Sequence[asyncio.Future[T]]) -> None:
    """Cancel the tasks still running and wait until every one has ended, through a cancel of
    the stage too, so no request outlives it; such a cancel is raised once they have ended."""
    for task in tasks:
        task.cancel()
    cancelled: asyncio.CancelledError | None = None
    while not all(task.done() for task in tasks):
        try:
            await asyncio.wait(tasks)
        except asyncio.CancelledError as e:
            cancelled = e
    if cancelled is not None:
        raise cancelled


def first_failure[T](tasks: Sequence[asyncio.Future[T]]) -> BaseException | None:
    """The error of the first task in order that failed, if one did; every task has ended, and
    those cancelled have none. Every error is read, so none is reported unretrieved."""
    errors = [t.exception() for t in tasks if not t.cancelled()]
    return next((e for e in errors if e is not None), None)


def answered[T](task: asyncio.Future[T]) -> bool:
    """Whether an ended task has a result: it was neither cancelled nor failed."""
    return not task.cancelled() and task.exception() is None
