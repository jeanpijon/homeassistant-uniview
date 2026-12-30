"""A local RTSP forwarder that asks the NVR to send a recording as fast as it can, and ends a replay that has run out.

The NVR plays a recording back at the speed it was recorded, unless the PLAY request carries `Rate-Control: no`
(probed live on an NVR302-08S: a minute of recording, about 15 MB, arrives in 7 s, eight times real time; `Scale: N`
is as fast but the NVR then damages HEVC packets, ffmpeg complains "Illegal combination of S and E bit"). ffmpeg cannot
add a header to its requests, so it talks to this forwarder, which passes everything on to the NVR unchanged except
that it adds the headers to each PLAY. ffmpeg still does the login (Digest does not cover the extra header) and the
interleaved RTP goes through without being looked at.

The NVR does not end a replay: after the last frame of the window it just goes quiet, and ffmpeg would wait for its
own socket timeout (5 s) and then for an answer to its TEARDOWN (5 s more). So when the NVR has sent video and then
nothing for `idle` seconds, the forwarder closes the connection, which ffmpeg takes as the end of the file.

The third job is repairing the video. The NVR sends some small HEVC pictures (P-frames, a few per keyframe interval)
as a fragmentation unit with both the start and the end bit set. That is a whole NAL unit in one packet, but ffmpeg's
depacketizer rejects it ("Illegal combination of S and E bit in RTP/HEVC packet") and drops the picture, and every
picture that refers to it then fails to decode, up to the next keyframe (12 s on these cameras). The forwarder rewrites
such a packet as a plain single-NAL packet. Which packets are HEVC video comes from the SDP of the DESCRIBE answer.
"""
from __future__ import annotations

import asyncio
import logging
import re

_LOGGER = logging.getLogger(__name__)

RTSP_PORT = 554
LIMIT = 1 << 16
# More than the answer to a PLAY (a few hundred bytes) and a packet or two of video: the replay has started.
STARTED_AFTER = 2048


_VIDEO_PT = re.compile(rb"a=rtpmap:(\d+) H265/90000")
_CONTENT_LENGTH = re.compile(rb"\r\ncontent-length:\s*(\d+)", re.IGNORECASE)
HEVC_FU = 49  # NAL unit type of a fragmentation unit


def fix_hevc_packet(packet: bytes, video_pt: int) -> bytes:
    """An RTP packet of HEVC video; a fragmentation unit with both S and E set becomes a single NAL unit packet."""
    if len(packet) < 16 or packet[1] & 0x7F != video_pt:
        return packet
    offset = 12 + 4 * (packet[0] & 0x0F)  # fixed header and CSRC list
    if packet[0] & 0x10:  # header extension: 4 bytes and as many words as it says (the NVR sends one)
        if len(packet) < offset + 4:
            return packet
        offset += 4 + 4 * int.from_bytes(packet[offset + 2:offset + 4], "big")
    if len(packet) < offset + 3 or (packet[offset] >> 1) & 0x3F != HEVC_FU or packet[offset + 2] & 0xC0 != 0xC0:
        return packet
    # PayloadHdr (F, type 49, layer, tid) + FU header (S, E, type) + data  ->  NAL header (F, type, layer, tid) + data
    nal_header = bytes(((packet[offset] & 0x81) | ((packet[offset + 2] & 0x3F) << 1), packet[offset + 1]))
    return packet[:offset] + nal_header + packet[offset + 3:]


def _is_fragment_start_end(buffer: bytearray, start: int, length: int, video_pt: int) -> bool:
    """Is buffer[start:start + length] an HEVC fragmentation unit with S and E set? (Looks, copies nothing.)"""
    if length < 16 or buffer[start + 1] & 0x7F != video_pt:
        return False
    offset = start + 12 + 4 * (buffer[start] & 0x0F)
    if buffer[start] & 0x10:
        if offset + 4 > start + length:
            return False
        offset += 4 + 4 * ((buffer[offset + 2] << 8) | buffer[offset + 3])
    return (offset + 3 <= start + length and (buffer[offset] >> 1) & 0x3F == HEVC_FU and buffer[offset + 2] & 0xC0 == 0xC0)


class StreamFixer:
    """The NVR-to-client direction: RTSP answers (text) and interleaved RTP/RTCP frames (`$`, channel, length, data).
    Everything passes through as it came, except that the video's S+E fragments are rewritten (fix_hevc_packet).
    If the stream is not what it expects it gives up and passes the rest through untouched."""

    def __init__(self) -> None:
        self._buffer = bytearray()
        self._video_pt: int | None = None
        self._gave_up = False

    def feed(self, data: bytes) -> bytes:
        if self._gave_up:
            return data
        buffer = self._buffer
        buffer += data
        size = len(buffer)
        out = bytearray()
        i = run = 0  # run: where the stretch that is passed on unchanged begins
        while i < size:
            if buffer[i] == 0x24:  # an interleaved frame
                if size - i < 4:
                    break
                length = (buffer[i + 2] << 8) | buffer[i + 3]
                if size - i < 4 + length:
                    break
                if (self._video_pt is not None and buffer[i + 1] % 2 == 0  # even channel: RTP (odd is RTCP)
                        and _is_fragment_start_end(buffer, i + 4, length, self._video_pt)):
                    out += buffer[run:i]
                    fixed = fix_hevc_packet(bytes(buffer[i + 4:i + 4 + length]), self._video_pt)
                    out += bytes((0x24, buffer[i + 1])) + len(fixed).to_bytes(2, "big") + fixed
                    run = i + 4 + length
                i += 4 + length
            elif size - i < 5 and b"RTSP/".startswith(bytes(buffer[i:])):  # the start of an answer is not here yet
                break
            elif buffer.startswith(b"RTSP/", i):  # an answer: header, then a body of Content-Length bytes
                end = buffer.find(b"\r\n\r\n", i)
                if end < 0:
                    break
                match = _CONTENT_LENGTH.search(bytes(buffer[i:end + 2]))
                length = int(match.group(1)) if match else 0
                if size - (end + 4) < length:
                    break
                if length and (found := _VIDEO_PT.search(bytes(buffer[end + 4:end + 4 + length]))):
                    self._video_pt = int(found.group(1))
                i = end + 4 + length
            else:  # not RTSP: pass everything on, unchanged, from here
                _LOGGER.debug("RTSP forwarder: unexpected data from the NVR, not repairing the video")
                self._gave_up = True
                i = size
        out += buffer[run:i]
        del buffer[:i]
        return bytes(out)


class RtspProxy:
    """Listens on a free port of 127.0.0.1 and forwards each connection to the NVR."""

    def __init__(self, host: str, port: int = RTSP_PORT, play_headers: dict[str, str] | None = None,
                 idle: float = 2.0, start_wait: float = 8.0) -> None:
        self.host = host
        self.port = port
        self.play_headers = play_headers or {}
        self.idle = idle  # s of silence after the video has started that end a replay
        self.start_wait = start_wait  # s the NVR may take to start sending after a PLAY
        self.listen_port: int | None = None
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task] = set()

    async def start(self) -> int:
        """Start listening (once) and return the local port."""
        if self._server is None:
            self._server = await asyncio.start_server(self._client, "127.0.0.1", 0, limit=LIMIT)
            self.listen_port = self._server.sockets[0].getsockname()[1]
        assert self.listen_port is not None
        return self.listen_port

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            self._server = None
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        upstream_writer: asyncio.StreamWriter | None = None
        pumps: list[asyncio.Task] = []
        try:
            try:
                upstream_reader, upstream_writer = await asyncio.wait_for(
                    asyncio.open_connection(self.host, self.port, limit=LIMIT), 5)
            except (OSError, asyncio.TimeoutError) as err:
                _LOGGER.debug("RTSP forwarder: %s:%s did not answer: %r", self.host, self.port, err)
                return
            playing = asyncio.Event()  # set when a PLAY has gone to the NVR
            pumps = [asyncio.create_task(self._to_nvr(reader, upstream_writer, playing)),
                     asyncio.create_task(self._to_client(upstream_reader, writer, playing))]
            done, _ = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
            for finished in done:
                if (err := finished.exception()) and not isinstance(err, (ConnectionError, asyncio.IncompleteReadError)):
                    _LOGGER.debug("RTSP forwarder stopped: %r", err)
        except asyncio.CancelledError:
            pass
        finally:
            # whichever side ended (or when stopped), nothing is left running
            for pump in pumps:
                pump.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
            for w in (writer, upstream_writer):
                if w is not None:
                    w.close()
            self._tasks.discard(task)

    async def _to_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, playing: asyncio.Event) -> None:
        """The NVR's answers and the video: as they come, until the NVR has gone quiet after sending a replay."""
        since_play = 0
        fixer = StreamFixer()
        while True:
            if not playing.is_set():
                wait = None
            else:
                wait = self.idle if since_play > STARTED_AFTER else self.start_wait
            try:
                data = await asyncio.wait_for(reader.read(LIMIT), wait)
            except asyncio.TimeoutError:
                _LOGGER.debug("RTSP forwarder: the NVR sent nothing for %s s: end of the replay", wait)
                return
            if not data:
                return
            if playing.is_set():
                since_play += len(data)
            if data := fixer.feed(data):
                writer.write(data)
                await writer.drain()

    async def _to_nvr(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, playing: asyncio.Event) -> None:
        """The client's requests (text) and its RTCP (`$` frames). Only PLAY is changed."""
        while True:
            first = await reader.readexactly(1)
            if first == b"$":  # an interleaved frame: channel, length, payload
                head = await reader.readexactly(3)
                payload = await reader.readexactly(int.from_bytes(head[1:], "big"))
                writer.write(first + head + payload)
            else:
                request = first + await reader.readuntil(b"\r\n\r\n")
                if request.startswith(b"PLAY "):
                    playing.set()
                    if self.play_headers:
                        extra = "".join(f"{key}: {value}\r\n" for key, value in self.play_headers.items())
                        request = request[:-2] + extra.encode() + b"\r\n"
                body = b""
                for line in request.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        body = await reader.readexactly(int(line.split(b":", 1)[1]))
                writer.write(request + body)
            await writer.drain()
