from __future__ import annotations

import asyncio

import pytest

from custom_components.uniview.rtsp_proxy import RtspProxy


class FakeNvr:
    """An RTSP server that writes down what it was sent and answers like the NVR (200, then a frame after PLAY)."""

    def __init__(self) -> None:
        self.requests: list[bytes] = []
        self.frames: list[bytes] = []
        self.after_play = b"$\x00\x00\x06video!"
        self.server: asyncio.Server | None = None

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self.server.close()
        await self.server.wait_closed()

    async def _handle(self, reader, writer) -> None:
        try:
            while True:
                first = await reader.readexactly(1)
                if first == b"$":
                    head = await reader.readexactly(3)
                    self.frames.append(first + head + await reader.readexactly(int.from_bytes(head[1:], "big")))
                    continue
                request = first + await reader.readuntil(b"\r\n\r\n")
                self.requests.append(request)
                cseq = request.split(b"CSeq: ")[1].split(b"\r\n")[0]
                writer.write(b"RTSP/1.0 200 OK\r\nCSeq: " + cseq + b"\r\n\r\n")
                if request.startswith(b"PLAY"):
                    writer.write(self.after_play)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


@pytest.fixture
async def nvr_rtsp():
    fake = FakeNvr()
    port = await fake.start()
    yield fake, port
    await fake.stop()


async def test_play_gets_the_speed_header_and_the_rest_goes_through(nvr_rtsp):
    fake, port = nvr_rtsp
    proxy = RtspProxy("127.0.0.1", port, {"Rate-Control": "no"})
    local = await proxy.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", local)
    writer.write(b"DESCRIBE rtsp://nvr/c1/b1/e2/replay/ RTSP/1.0\r\nCSeq: 1\r\nAuthorization: Digest username=\"a\"\r\n\r\n")
    assert await reader.readuntil(b"\r\n\r\n") == b"RTSP/1.0 200 OK\r\nCSeq: 1\r\n\r\n"
    writer.write(b"PLAY rtsp://nvr/c1/b1/e2/replay/ RTSP/1.0\r\nCSeq: 2\r\nRange: npt=0.000-\r\n\r\n")
    assert await reader.readuntil(b"\r\n\r\n") == b"RTSP/1.0 200 OK\r\nCSeq: 2\r\n\r\n"
    assert await reader.readexactly(10) == b"$\x00\x00\x06video!"  # the video comes back as it is
    writer.write(b"$\x01\x00\x04RTCP")  # the client's own interleaved frame goes to the NVR
    writer.write(b"TEARDOWN rtsp://nvr/c1/b1/e2/replay/ RTSP/1.0\r\nCSeq: 3\r\n\r\n")
    await reader.readuntil(b"\r\n\r\n")
    writer.close()
    describe, play, teardown = fake.requests
    assert describe == b"DESCRIBE rtsp://nvr/c1/b1/e2/replay/ RTSP/1.0\r\nCSeq: 1\r\nAuthorization: Digest username=\"a\"\r\n\r\n"
    assert play == b"PLAY rtsp://nvr/c1/b1/e2/replay/ RTSP/1.0\r\nCSeq: 2\r\nRange: npt=0.000-\r\nRate-Control: no\r\n\r\n"
    assert b"Rate-Control" not in teardown
    assert fake.frames == [b"$\x01\x00\x04RTCP"]
    await proxy.stop()


async def test_a_second_start_keeps_the_port_and_stop_closes_connections(nvr_rtsp):
    fake, port = nvr_rtsp
    proxy = RtspProxy("127.0.0.1", port, {"Rate-Control": "no"})
    assert await proxy.start() == await proxy.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy.listen_port)
    writer.write(b"OPTIONS * RTSP/1.0\r\nCSeq: 1\r\n\r\n")
    await reader.readuntil(b"\r\n\r\n")
    await proxy.stop()
    assert await reader.read() == b""  # closed, not left hanging
    writer.close()


async def test_a_nvr_that_does_not_answer_closes_the_client():
    proxy = RtspProxy("127.0.0.1", 1, {"Rate-Control": "no"})  # nothing listens on port 1
    reader, writer = await asyncio.open_connection("127.0.0.1", await proxy.start())
    assert await asyncio.wait_for(reader.read(), 5) == b""
    writer.close()
    await proxy.stop()


async def test_the_replay_ends_when_the_nvr_has_sent_it_all(nvr_rtsp):
    """The NVR does not end a replay, it goes quiet: the forwarder closes the connection, so ffmpeg sees the end of the file."""
    fake, port = nvr_rtsp
    fake.after_play = b"$\x00\x0f\xa0" + b"x" * 4000  # four kilobytes of video, then nothing
    proxy = RtspProxy("127.0.0.1", port, {"Rate-Control": "no"}, idle=0.3)
    reader, writer = await asyncio.open_connection("127.0.0.1", await proxy.start())
    writer.write(b"PLAY rtsp://nvr/c1/b1/e2/replay/ RTSP/1.0\r\nCSeq: 1\r\n\r\n")
    started = asyncio.get_running_loop().time()
    data = await asyncio.wait_for(reader.read(), 5)  # until the forwarder closes
    assert data.startswith(b"RTSP/1.0 200 OK") and len(data) > 4000
    assert asyncio.get_running_loop().time() - started < 3
    writer.close()
    await proxy.stop()


async def test_a_nvr_that_is_slow_to_start_is_waited_for(nvr_rtsp):
    """Before any video has come the forwarder waits (start_wait), it does not take the quiet for the end."""
    fake, port = nvr_rtsp
    fake.after_play = b""  # the answer to the PLAY only, no video yet
    proxy = RtspProxy("127.0.0.1", port, {"Rate-Control": "no"}, idle=0.2, start_wait=5)
    reader, writer = await asyncio.open_connection("127.0.0.1", await proxy.start())
    writer.write(b"PLAY rtsp://nvr/c1/b1/e2/replay/ RTSP/1.0\r\nCSeq: 1\r\n\r\n")
    await reader.readuntil(b"\r\n\r\n")
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(reader.read(), 1)  # still open after 1 s of silence (idle is only 0.2 s)
    writer.close()
    await proxy.stop()
