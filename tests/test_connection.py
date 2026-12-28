#!/usr/bin/env python3
"""Tests for the coordinator's connection handling, against a local TCP server.

Same stand-ins as the other wiring tests (see ha_stubs.py), but the socket is
real. The timeouts and reconnect delays are shortened to keep it fast.
"""

import asyncio
import contextlib
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from ha_stubs import fake_entry, load  # noqa: E402

coordinator_module = load("coordinator")
Coordinator = coordinator_module.RainDirectorCoordinator


def frame(payload):
    checksum = 0x3C
    for ch in payload:
        checksum ^= ord(ch)
    return f"<{payload}{checksum:02x}\r"


LEVEL_50 = "partial\r" + frame("20533200")


class Records(logging.Handler):
    """Collects (level, message) of everything the coordinator logs."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.items = []

    def emit(self, record):
        self.items.append((record.levelno, record.getMessage()))

    def warnings(self):
        return [text for level, text in self.items if level >= logging.WARNING]


@contextlib.asynccontextmanager
async def running(on_connect, **overrides):
    """Run a coordinator against a server that calls `on_connect` per connection."""
    logger, records = coordinator_module._LOGGER, Records()
    saved = {name: getattr(coordinator_module, name) for name in overrides}
    for name, value in overrides.items():
        setattr(coordinator_module, name, value)
    logger.addHandler(records)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    tasks = set()

    async def handle(reader, writer):
        tasks.add(asyncio.current_task())
        with contextlib.suppress(OSError):
            await on_connect(writer)
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    c = Coordinator(object(), fake_entry(host="127.0.0.1", port=port))
    await c.async_start()
    try:
        yield c, records
    finally:
        await c.async_stop()
        server.close()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        logger.removeHandler(records)
        for name, value in saved.items():
            setattr(coordinator_module, name, value)


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


async def hold(writer):
    await writer.drain()
    await asyncio.sleep(60)


async def test_connected_only_once_data_arrives():
    go = asyncio.Event()

    async def on_connect(writer):
        await go.wait()
        writer.write(LEVEL_50.encode())
        await hold(writer)

    async with running(on_connect) as (c, _):
        await asyncio.sleep(0.05)
        assert c.data.connected is False
        go.set()
        await until(lambda: c.data.tank_level == 50)
        assert c.data.connected is True


async def test_corrupt_frame_does_not_stop_the_reader():
    async def on_connect(writer):
        writer.write(("x\r" + frame("2053zz00") + frame("20533300")).encode())
        await hold(writer)

    async with running(on_connect) as (c, _):
        await until(lambda: c.data.tank_level == 51)


async def test_unexpected_error_reconnects_instead_of_ending_the_task():
    connections = []

    async def on_connect(writer):
        connections.append(1)
        writer.write(LEVEL_50.encode())
        await hold(writer)

    async with running(on_connect, _RECONNECT_DELAY_INITIAL=0.01) as (c, records):
        await until(lambda: c.data.tank_level == 50)
        original, c._handle_line = c._handle_line, None  # calling it now raises
        c._decoder.reset_connection()
        c._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await c._task
        c._set_connected(False)
        await c.async_start()
        await until(lambda: any("Unexpected error" in text for text in records.warnings()))
        c._handle_line = original
        await until(lambda: c.data.tank_level == 50)
        assert len(connections) >= 3


async def test_silent_connection_is_treated_as_lost():
    async def on_connect(writer):
        writer.write(LEVEL_50.encode())
        await hold(writer)

    async with running(on_connect, _READ_TIMEOUT=0.1) as (c, records):
        await until(lambda: c.data.connected)
        await until(lambda: not c.data.connected)
        assert "no bus traffic" in records.warnings()[0]


async def _delays(on_connect, count):
    """The first `count` reconnect delays asked for, without waiting for them."""
    delays, real_sleep = [], asyncio.sleep

    class FakeAsyncio:
        def __getattr__(self, name):
            return getattr(asyncio, name)

        async def sleep(self, delay):
            delays.append(delay)
            await real_sleep(0 if len(delays) < count else 60)

    async with running(on_connect, asyncio=FakeAsyncio()) as (_, records):
        await until(lambda: len(delays) >= count)
    return delays, records


async def test_backoff_starts_over_after_a_working_connection():
    async def on_connect(writer):
        writer.write(LEVEL_50.encode())
        await writer.drain()

    delays, _ = await _delays(on_connect, 4)
    assert delays == [5, 5, 5, 5], delays


async def test_backoff_grows_and_warns_once_while_nothing_works():
    async def on_connect(writer):
        pass

    delays, records = await _delays(on_connect, 6)
    assert delays == [5, 10, 20, 40, 60, 60], delays
    assert len(records.warnings()) == 1, records.warnings()


if __name__ == "__main__":
    failures = 0
    tests = [v for k, v in list(globals().items()) if k.startswith("test_")]
    for test in tests:
        try:
            asyncio.run(test())
            print(f"PASS  {test.__name__}")
        except AssertionError as exc:
            failures += 1
            print(f"FAIL  {test.__name__}: {exc!r}")
        except Exception as exc:  # surface wiring errors clearly
            failures += 1
            print(f"ERROR {test.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    sys.exit(1 if failures else 0)
