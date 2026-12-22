"""Local patch: encode each stream once and serve the player's byte ranges from that file.

Some Yotos (seen: 4th Gen, YotoOS v1.0.29+) do not download a track ahead and hang up; they keep a
buffer of a few seconds and ask for it in small ranges (40 KB, then 2-4 KB at a time, several per
second). Upstream starts a new ffmpeg for every range: ~120 ms per request on a Raspberry Pi, barely
faster than real time, so the player runs dry (stutter) and, past a stall, skips to the next track.

Here the first near-start request of a playback starts ONE encoding of [base, end) into a temporary
file; every range is then read from it, waiting only if the encoder has not got that far yet. A range
far beyond what is encoded (the player's probe of the last bytes, for an ID3v1 tag, or a resume at an
arbitrary offset) is left to the old per-request path, so it neither starts nor waits for a whole
encode. The file is dropped when the playback moves on.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

DIR = "/tmp/yoto-stream-cache"
MAX_BYTES = 400 * 1024 * 1024       # a stream longer than this (~14 h at 64 kbps) keeps the old path
MAX_TOTAL = 512 * 1024 * 1024       # all cached tracks together; the pod's /tmp emptyDir is 1Gi
FAR = 512 * 1024                    # a range starting this far past the encoded part: old path
IDLE = 300                          # seconds a file is kept once its playback has gone


@dataclass
class Encoded:
    key: tuple
    path: str
    total: int
    written: int = 0
    done: bool = False
    error: str = ""
    used: float = field(default_factory=time.monotonic)
    started: float = field(default_factory=time.monotonic)
    cond: asyncio.Condition = field(default_factory=asyncio.Condition)
    task: asyncio.Task | None = None


class StreamCache:
    def __init__(self, encoder, pm):
        self.encoder, self.pm = encoder, pm
        self.by_slot: dict[str, Encoded] = {}
        self._n = 0
        shutil.rmtree(DIR, ignore_errors=True)
        os.makedirs(DIR, exist_ok=True)

    @staticmethod
    def _key(pb) -> tuple:
        return (id(pb), pb.item_id, pb.abs_session, round(pb.base, 3), round(pb.duration, 3),
                pb.speed, pb.book_idx, pb.layout, pb.track)

    def get(self, pb, first_byte: int = 0) -> Encoded | None:
        """The encoding for this playback as it stands now (base, end, speed), started if needed.

        A range far from the start (the end-of-file probe, or a resume at an arbitrary byte) does not
        start an encode: it would be wasted, and the per-request path serves it just as well.
        """
        self._purge()
        total = self.pm.length_bytes(pb)
        if total <= 0 or total > MAX_BYTES:
            return None
        key = self._key(pb)
        e = self.by_slot.get(pb.slot)
        if e and e.key == key and not e.error:
            e.used = time.monotonic()
            return e
        if e:
            self._drop(pb.slot)
        if first_byte > FAR:
            return None
        if self._total() + total > MAX_TOTAL:
            log.warning("stream cache is full (%d MB); serving %s with one ffmpeg per range",
                        self._total() // (1024 * 1024), pb.slot)
            return None
        self._n += 1
        path = os.path.join(DIR, f"{pb.slot}-{self._n}.mp3")
        open(path, "wb").close()
        e = Encoded(key, path, total)
        e.task = asyncio.get_running_loop().create_task(self._fill(e, pb, pb.base, pb.duration))
        self.by_slot[pb.slot] = e
        return e

    def _total(self) -> int:
        return sum(e.total for e in self.by_slot.values())

    async def _fill(self, e: Encoded, pb, start: float, end: float):
        try:
            with open(e.path, "wb") as f:
                async for chunk in self.encoder.exact(self.pm.audio(self.encoder, pb, start, end), e.total):
                    f.write(chunk)
                    f.flush()
                    e.written += len(chunk)
                    async with e.cond:
                        e.cond.notify_all()
            log.info("%s: encoded %.0fs of audio once in %.1fs (%d KB)", pb.title or pb.slot,
                     e.total / self.pm.rate(pb), time.monotonic() - e.started, e.total // 1024)
        except asyncio.CancelledError:
            raise
        except Exception as ex:                       # readers pad with silence; the next request retries
            e.error = f"{type(ex).__name__}: {ex}"
            log.warning("%s: encoding for the stream failed: %s", pb.title or pb.slot, e.error)
        finally:
            e.done = True
            async with e.cond:
                e.cond.notify_all()

    def serves(self, e: Encoded | None, start: int) -> bool:
        """Whether a range starting at this byte should be read from the encoding."""
        return e is not None and not e.error and (e.done or start <= e.written + FAR)

    async def read(self, e: Encoded, start: int, n: int):
        """Bytes [start, start + n) of the encoding, as they become available."""
        pos, end = start, min(start + n, e.total)
        with open(e.path, "rb") as f:
            while pos < end:
                if e.written <= pos and not e.done:
                    async with e.cond:
                        await e.cond.wait_for(lambda: e.written > pos or e.done)
                if e.written <= pos:
                    return                            # encoding ended short: exact() pads the rest
                f.seek(pos)
                data = f.read(min(end, e.written) - pos)
                if not data:
                    return
                pos += len(data)
                e.used = time.monotonic()
                yield data

    def _drop(self, slot: str):
        e = self.by_slot.pop(slot, None)
        if not e:
            return
        if e.task and not e.task.done():
            e.task.cancel()
        try:
            os.unlink(e.path)                         # readers with the file open keep reading it
        except OSError:
            pass

    def _purge(self):
        t = time.monotonic()
        for slot, e in list(self.by_slot.items()):
            if (t - e.used > IDLE and slot not in self.pm.by_slot) or t - e.used > 6 * IDLE:
                self._drop(slot)

    def close(self):
        for slot in list(self.by_slot):
            self._drop(slot)
        shutil.rmtree(DIR, ignore_errors=True)
