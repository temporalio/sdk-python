"""Ordinary SDK workflow with the same command sequence as the Waspy guest."""

import asyncio
from datetime import timedelta

import temporalio.workflow as workflow


@workflow.defn
class WaspyRoundTrip:
    def __init__(self) -> None:
        self.signals = 0
        self.signal_sum = 0

    @workflow.signal
    def advance(self, value: int) -> None:
        self.signals += 1
        self.signal_sum += value

    @workflow.run
    async def run(self, rounds: int) -> int:
        total = 0
        for completed in range(rounds):
            await workflow.wait_condition(lambda: self.signals > completed)
            if completed % 128 == 0:
                await asyncio.sleep(0.001)
            total = await workflow.execute_activity(
                "waspy_echo",
                total + completed,
                result_type=int,
                start_to_close_timeout=timedelta(seconds=5),
            )
        return total + self.signal_sum
