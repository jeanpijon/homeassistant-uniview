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
"""
from __future__ import annotations

import asyncio
import logging

_LOGGER = logging.getLogger(__name__)

RTSP_PORT = 554
LIMIT = 1 << 16
# More than the answer to a PLAY (a few hundred bytes) and a packet or two of video: the replay has started.
STARTED_AFTER = 2048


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
