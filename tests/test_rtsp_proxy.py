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
        self.describe: bytes | None = None  # a complete answer to a DESCRIBE (with an SDP), else the plain 200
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
                if request.startswith(b"DESCRIBE") and self.describe:
                    writer.write(self.describe)
                else:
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


# -- repairing the video ------------------------------------------------------------------------------------------

from custom_components.uniview.rtsp_proxy import StreamFixer, fix_hevc_packet  # noqa: E402

VIDEO_PT = 108


def rtp(payload: bytes, pt: int = VIDEO_PT, extension: bool = True, csrc: int = 0) -> bytes:
    """An RTP packet the way the NVR makes them: a header extension of four words, then the payload."""
    first = 0x80 | (0x10 if extension else 0) | csrc
    packet = bytes([first, 0x80 | pt]) + b"\x00\x01" + b"\x00\x00\x00\x10" + b"\x00\x00\x00\x00" + b"\x00\x00\x00\x00" * csrc
    if extension:
        packet += b"\xbe\xde\x00\x04" + b"\x11\x22\x33\x44" * 4
    return packet + payload


def fu(flags: int, nal_type: int = 1, data: bytes = b"PICTURE") -> bytes:
    """A fragmentation unit (NAL type 49) of an HEVC NAL unit of `nal_type`, layer 0, temporal id 1."""
    return bytes([49 << 1, 0x01, flags | nal_type]) + data


def frame(channel: int, packet: bytes) -> bytes:
    return b"$" + bytes([channel]) + len(packet).to_bytes(2, "big") + packet


def test_a_fragment_with_start_and_end_becomes_a_single_nal_unit():
    fixed = fix_hevc_packet(rtp(fu(0xC0)), VIDEO_PT)
    assert fixed == rtp(bytes([1 << 1, 0x01]) + b"PICTURE")  # NAL header: type 1, layer 0, tid 1, then the data
    assert len(fixed) == len(rtp(fu(0xC0))) - 1
    csrc = rtp(fu(0xC0, 19), extension=False, csrc=2)  # 19 = IDR_W_RADL, a header with CSRC and no extension
    assert fix_hevc_packet(csrc, VIDEO_PT) == rtp(bytes([19 << 1, 0x01]) + b"PICTURE", extension=False, csrc=2)


@pytest.mark.parametrize("packet", [
    rtp(fu(0x80)),  # first fragment of several
    rtp(fu(0x00)),  # a middle one
    rtp(fu(0x40)),  # the last one
    rtp(bytes([1 << 1, 0x01]) + b"already a single NAL unit"),
    rtp(fu(0xC0), pt=0),  # not the video (audio)
    b"\x80\x6c\x00",  # too short to be anything
])
def test_other_packets_are_left_as_they_are(packet):
    assert fix_hevc_packet(packet, VIDEO_PT) == packet


SDP = (b"v=0\r\nm=video 0 RTP/AVP 108\r\na=rtpmap:108 H265/90000\r\na=control:trackID=0\r\n"
       b"m=audio 0 RTP/AVP 8\r\na=rtpmap:8 PCMA/8000\r\n")
ANSWER = b"RTSP/1.0 200 OK\r\nCSeq: 2\r\nContent-Type: application/sdp\r\nContent-Length: %d\r\n\r\n" % len(SDP) + SDP


def stream() -> tuple[bytes, bytes]:
    """What the NVR sends (an answer with the SDP, a plain PLAY answer, then frames) and what should come out."""
    plain = b"RTSP/1.0 200 OK\r\nCSeq: 4\r\n\r\n"
    frames = [(0, rtp(fu(0xC0, 1, b"x" * 300))), (1, b"\x80\xc8RTCP"), (0, rtp(fu(0x80))), (2, rtp(fu(0xC0), pt=8)), (0, rtp(fu(0xC0)))]
    sent = ANSWER + plain + b"".join(frame(c, p) for c, p in frames)
    fixed = [(c, fix_hevc_packet(p, VIDEO_PT) if c == 0 else p) for c, p in frames]
    return sent, ANSWER + plain + b"".join(frame(c, p) for c, p in fixed)


def test_the_stream_is_repaired_whole_or_in_any_pieces():
    sent, expected = stream()
    assert expected != sent and len(expected) == len(sent) - 2  # two of the video packets lost a byte
    assert StreamFixer().feed(sent) == expected
    for step in (1, 3, 7, 64):  # a read can end anywhere, also inside a header or a frame
        fixer, out = StreamFixer(), b""
        for i in range(0, len(sent), step):
            out += fixer.feed(sent[i:i + step])
        assert out == expected, step


def test_nothing_is_changed_before_the_sdp_names_the_video():
    frames = frame(0, rtp(fu(0xC0)))
    fixer = StreamFixer()
    assert fixer.feed(b"RTSP/1.0 200 OK\r\nCSeq: 1\r\n\r\n" + frames) == b"RTSP/1.0 200 OK\r\nCSeq: 1\r\n\r\n" + frames


def test_a_stream_it_does_not_understand_is_passed_on():
    fixer = StreamFixer()
    assert fixer.feed(ANSWER + b"garbage that is not RTSP") == ANSWER + b"garbage that is not RTSP"
    assert fixer.feed(frame(0, rtp(fu(0xC0)))) == frame(0, rtp(fu(0xC0)))  # and stays out of the way afterwards


async def test_the_forwarder_repairs_what_it_forwards(nvr_rtsp):
    fake, port = nvr_rtsp
    fake.describe = ANSWER
    fake.after_play = frame(0, rtp(fu(0xC0))) + frame(0, rtp(fu(0x80))) + frame(1, b"\x80\xc8" + b"x" * 3000)  # (RTCP: enough bytes to count as started)
    proxy = RtspProxy("127.0.0.1", port, {"Rate-Control": "no"}, idle=0.3)
    reader, writer = await asyncio.open_connection("127.0.0.1", await proxy.start())
    writer.write(b"DESCRIBE rtsp://nvr/c1/b1/e2/replay/ RTSP/1.0\r\nCSeq: 1\r\n\r\n")
    head = await reader.readuntil(b"\r\n\r\n")
    assert b"RTSP/1.0 200 OK" in head and await reader.readexactly(len(SDP)) == SDP
    writer.write(b"PLAY rtsp://nvr/c1/b1/e2/replay/ RTSP/1.0\r\nCSeq: 2\r\n\r\n")
    await reader.readuntil(b"\r\n\r\n")
    data = await asyncio.wait_for(reader.read(), 5)
    assert data == (frame(0, rtp(bytes([1 << 1, 0x01]) + b"PICTURE")) + frame(0, rtp(fu(0x80)))
                    + frame(1, b"\x80\xc8" + b"x" * 3000))
    writer.close()
    await proxy.stop()
