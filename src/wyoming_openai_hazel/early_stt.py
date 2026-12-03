"""Early ("speculative") transcription.

Home Assistant decides the command is finished only after ~0.7 s of silence and only then sends ``audio-stop``; a stock
bridge starts the speech-to-text request at that moment. Here the request starts as soon as ``silence_ms`` (300 ms) of real
silence follows speech, using the audio received so far. When ``audio-stop`` arrives and nothing but silence came in between,
the finished (or nearly finished) answer is used - the answer is ready when Home Assistant asks for it. If sound came back, the
early answer is thrown away and the normal request runs exactly as upstream would run it, so the text can only differ from the
stock bridge for sounds quieter than the silence threshold (see detector.py).

When the speech server is limited to a number of requests at once (``STT_CONCURRENT_REQUESTS`` in wyoming_openai 0.10.0 and later,
shared by every connection), the early request takes one of those slots for as long as it runs, so the server never sees
more requests than the limit. Upstream takes its own slot before it asks for the answer, so the early request must never wait
for one at that point: a request that has not got its slot yet is dropped and the normal request runs in the slot upstream holds,
and a request that is running gives its slot back as soon as it is handed over, because the slot upstream holds now covers it.

A slow early request is never given up on: it is the one request this utterance needs, the stock bridge would wait for its own
request just as long, and sending the same audio again would only queue behind it on a busy speech server. Only an early request
that FAILED is replaced by the normal request.

``EarlyStt`` is the per-connection controller (pure asyncio, testable with a fake request function) and ``EarlyClient`` is a
thin stand-in for the OpenAI client that hands the early answer to upstream's own code at ``audio-stop``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from .detector import EndpointDetector, Signal

_LOGGER = logging.getLogger(__name__)

AudioFormat = tuple[int, int, int]   # rate, width (bytes), channels


class Slot(Protocol):
    def release(self) -> None: ...


class Limit(Protocol):
    """What this module needs of a shared limit (wyoming_openai's ``ConcurrencyLimit``): wait for a slot, give it back."""

    async def acquire(self) -> Slot: ...


@dataclass(frozen=True)
class Taken:
    task: asyncio.Future
    lead_ms: float                       # how long before audio-stop the early request started
    release_slot: Callable[[], None]     # gives back the slot the early request holds, for the caller's own slot covers it now


class _Flight:
    """One early request: its task and, while it runs, the slot it holds."""

    def __init__(self, *, queued: bool) -> None:
        self.task: asyncio.Future | None = None
        self.queued = queued             # waiting for a slot, so not at the speech server yet
        self._slot: Slot | None = None

    def got_slot(self, slot: Slot) -> None:
        self._slot = slot
        self.queued = False

    def release(self) -> None:
        slot, self._slot = self._slot, None
        if slot is not None:
            slot.release()


class EarlyStt:
    def __init__(self, *, request: Callable[[bytes, AudioFormat], Awaitable[Any]], silence_ms: float = 300.0,
                 min_speech_ms: float = 250.0, resume_ms: float = 100.0, max_passes: int = 3,
                 clock: Callable[[], float] = time.perf_counter, limit: Limit | None = None) -> None:
        # ``request`` is called at once, in the middle of the audio-chunk event, and returns what to await: whatever it needs
        # to know about the utterance is read then, not when the task gets its first turn.
        self._request = request
        self._limit = limit
        self._detector = EndpointDetector(silence_ms=silence_ms, min_speech_ms=min_speech_ms, resume_ms=resume_ms,
                                          max_passes=max_passes)
        self._clock = clock
        self._active = False
        self._fmt: AudioFormat = (16000, 2, 1)
        self._pcm = bytearray()
        self._flight: _Flight | None = None
        self._launched_at = 0.0

    # ----- per-utterance lifecycle -------------------------------------------------------------------------------
    def begin(self, fmt: AudioFormat) -> None:
        self._cancel()
        self._detector.reset()
        self._fmt = fmt
        self._pcm = bytearray()
        self._active = True

    def idle(self) -> None:
        """This utterance cannot use early transcription (e.g. streaming or realtime model)."""
        self._cancel()
        self._active = False

    def feed(self, audio: bytes) -> None:
        if not self._active or not audio:
            return
        self._pcm += audio
        try:
            rate, width, channels = self._fmt
            signal = self._detector.feed(audio, rate=rate, width=width, channels=channels)
        except Exception:   # never let the extra break the stock behaviour
            _LOGGER.exception("early-stt: detector failed, switching it off for this utterance")
            self.idle()
            return
        if signal is Signal.LAUNCH:
            self._launch()
        elif signal is Signal.RESUMED and self._flight is not None:
            _LOGGER.info("early-stt: dropped, audio resumed %.0f ms after the early request started",
                         (self._clock() - self._launched_at) * 1000)
            self._cancel()

    def take(self) -> Taken | None:
        """At ``audio-stop``: the early request if it still covers everything that was heard, else None."""
        flight = self._flight
        if not self._active or flight is None or not self._detector.covers_everything:
            self._cancel()
            return None
        if flight.queued:
            # The caller holds a slot already and this request still waits for one: with every slot taken they would wait for
            # each other. The normal request runs in the caller's slot instead.
            _LOGGER.info("early-stt: the early request had no free slot yet - transcribing normally")
            self._cancel()
            return None
        self._flight = None   # handed over: the caller owns it now
        return Taken(flight.task, (self._clock() - self._launched_at) * 1000, flight.release)

    def end(self) -> None:
        self._cancel()
        self._active = False

    # ----- internals ---------------------------------------------------------------------------------------------
    def _launch(self) -> None:
        pcm, fmt = bytes(self._pcm), self._fmt
        try:
            awaitable = self._request(pcm, fmt)
        except Exception:   # never let the extra break the stock behaviour
            _LOGGER.exception("early-stt: could not build the early request, switching it off for this utterance")
            self.idle()
            return
        self._launched_at = self._clock()
        flight = _Flight(queued=self._limit is not None)
        flight.task = asyncio.ensure_future(self._run(flight, awaitable))
        flight.task.add_done_callback(lambda t: t.cancelled() or t.exception())   # mark the error as seen
        flight.task.add_done_callback(lambda _t: _close(awaitable))               # a request cancelled before it began is never awaited
        self._flight = flight
        _LOGGER.info("early-stt: request started after %.0f ms of silence (%.0f ms of audio so far)",
                     self._detector.silence_ms, len(pcm) / (fmt[0] * fmt[1] * fmt[2]) * 1000)

    async def _run(self, flight: _Flight, awaitable: Awaitable[Any]) -> Any:
        """The request, in a slot of the shared limit if there is one. The slot is given back however the request ends."""
        try:
            if self._limit is not None:
                flight.got_slot(await self._limit.acquire())
            return await awaitable
        finally:
            flight.release()

    def _cancel(self) -> None:
        flight, self._flight = self._flight, None
        if flight is not None and flight.task is not None and not flight.task.done():
            flight.task.cancel()      # its slot goes back when the request has been torn down, not before


def _close(awaitable: Awaitable[Any]) -> None:
    close = getattr(awaitable, "close", None)
    if close is not None:
        close()


class _Transcriptions:
    def __init__(self, real: Any, early: EarlyStt) -> None:
        self._real, self._early = real, early

    async def create(self, **kwargs: Any) -> Any:
        taken = self._early.take()
        if taken is not None:
            state = "already finished" if taken.task.done() else "still running"
            taken.release_slot()   # the slot the caller holds covers this request from here on
            try:
                # No time limit and no shield: a request that is merely slow is waited for. The stock bridge would wait just as
                # long for its own request, and a second request for the same audio would only queue behind this one on a busy
                # speech server. If this handler is cancelled, asyncio cancels the awaited request with it: nothing is orphaned.
                result = await taken.task
            except Exception as exc:   # the early request FAILED - only then is the normal request sent instead
                _LOGGER.warning("early-stt: early request failed (%r) - transcribing normally", exc)
            else:
                _LOGGER.info("early-stt: used the early answer (request began %.0f ms before audio-stop, %s)",
                             taken.lead_ms, state)
                return result
        return await self._real.create(**kwargs)

    async def create_early(self, **kwargs: Any) -> Any:
        """The real request, used for the early pass itself."""
        return await self._real.create(**kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class _Audio:
    def __init__(self, real: Any, early: EarlyStt) -> None:
        self._real = real
        self.transcriptions = _Transcriptions(real.transcriptions, early)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class EarlyClient:
    """Stands in for the OpenAI client held by the handler; everything but ``audio.transcriptions.create`` is forwarded."""

    def __init__(self, real: Any, early: EarlyStt) -> None:
        self._real = real
        self.audio = _Audio(real.audio, early)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)
