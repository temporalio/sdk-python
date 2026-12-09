import asyncio


async def work(value: int) -> int:
    await asyncio.sleep(0.001)
    return value * 2


async def main() -> None:
    left, right = await asyncio.gather(work(4), work(7))
    print(left + right)


if __name__ == "__main__":
    asyncio.run(main())
