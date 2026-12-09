"""Typed workflow state machine compiled into Wasm by Waspy.

The integer-only ABI keeps the experiment independent of Waspy's object ABI.
The Temporal adapter owns only protobuf transport and command sequence numbers.
"""

rounds: int = 0
signals: int = 0
signal_sum: int = 0
completed: int = 0
total: int = 0
stage: int = 0


def initialize(count: int) -> None:
    global rounds
    rounds = count


def signal(value: int) -> None:
    global signals, signal_sum
    signals += 1
    signal_sum += value


def timer_fired() -> None:
    global stage
    stage = 2


def activity_resolved(value: int) -> None:
    global completed, total, stage
    completed += 1
    total = value
    stage = 0


def next_command() -> int:
    # 0 = wait, 1 = timer, 2 = activity, 3 = complete.
    global stage
    if stage == 0:
        if completed == rounds:
            stage = 4
            return 3
        if signals > completed:
            if completed % 128 == 0:
                stage = 1
                return 1
            stage = 3
            return 2
    if stage == 2:
        stage = 3
        return 2
    return 0


def command_value() -> int:
    if stage == 4:
        return total + signal_sum
    return total + completed
