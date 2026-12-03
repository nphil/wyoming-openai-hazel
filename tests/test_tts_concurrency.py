"""HAZEL_TTS_CONCURRENCY: how many text-to-speech requests the speech server is sent at the same time.

It is upstream's own TTS_CONCURRENT_REQUESTS (default 3): the extra sets that setting unless it was set on purpose. A long text
arrives as several sentences; the bridge asks the speech server for all of them at once (up to the limit) and plays them in order.
The backend stub counts how many requests it served at the same moment. Since wyoming_openai 0.10.0 the limit covers all
connections together; before, it applied to each connection on its own.
"""

from __future__ import annotations

import asyncio
import sys

import pytest
from inproc import UPSTREAM_SHARES_LIMITS
from stubs import tts_frequency, tts_pcm
from wyoming_client import Synthesis
from wyoming_openai_hazel.__main__ import apply_tts_concurrency
from wyoming_openai_hazel.config import HazelConfig

FOUR = ["The kettle is boiling now.", "The back door is open.", "The garden lamp is on.", "The fan upstairs is off."]
SEVEN = [f"Sentence number {word} is here." for word in ("one", "two", "three", "four", "five", "six", "seven")]


def expected_pcm(backend, sentences: list[str]) -> bytes:
    """What the stub's answers add up to when the sentences are played in order."""
    return b"".join(tts_pcm(s, n_chunks=backend.n_chunks, chunk_samples=backend.chunk_samples) for s in sentences)


def asked_for(backend) -> list[str]:
    return sorted(" ".join(r.input.split()) for r in backend.tts_requests)


def check_complete_and_in_order(result: Synthesis, backend, sentences: list[str]) -> None:
    assert len({tts_frequency(s) for s in sentences}) == len(sentences), "the test sentences must sound different"
    assert asked_for(backend) == sorted(sentences), "the text was not split into the expected sentences"
    assert result.synthesize_stopped and result.audio_stopped
    assert result.pcm == expected_pcm(backend, sentences), "audio is missing, repeated or out of order"


@pytest.fixture(autouse=True)
def _slow_enough_to_overlap(backend) -> None:
    # Every answer takes ~0.4 s, far longer than the few milliseconds it takes the bridge to start all of them.
    backend.n_chunks, backend.chunk_delay_s = 5, 0.1


@pytest.mark.parametrize(("limit", "sentences", "expected_in_flight"), [
    pytest.param("1", FOUR, 1, id="limit-1"),
    pytest.param("2", FOUR, 2, id="limit-2"),
    pytest.param("3", FOUR, 3, id="limit-3"),
    pytest.param("5", SEVEN, 5, id="limit-5-is-above-upstreams-3"),
])
async def test_the_speech_server_never_sees_more_requests_at_once_than_the_limit(bridge, backend, limit, sentences,
                                                                              expected_in_flight) -> None:
    b = await bridge(HAZEL_TTS_CONCURRENCY=limit)
    result = await b.client().synthesize(" ".join(sentences))
    assert backend.tts_max_in_flight <= int(limit), "more requests ran at once than the limit allows"
    assert backend.tts_max_in_flight == expected_in_flight, "the limit was not used up although enough sentences were waiting"
    check_complete_and_in_order(result, backend, sentences)
    assert f"tts-concurrency({limit})" in b.stderr
    assert b.stderr.count(f"HAZEL_TTS_CONCURRENCY={limit} is applied as TTS_CONCURRENT_REQUESTS={limit}") == 1


async def test_an_explicit_upstream_setting_wins_over_the_extra(bridge, backend) -> None:
    b = await bridge(HAZEL_TTS_CONCURRENCY="1", TTS_CONCURRENT_REQUESTS="2")
    result = await b.client().synthesize(" ".join(FOUR))
    assert backend.tts_max_in_flight == 2, "TTS_CONCURRENT_REQUESTS is upstream's own setting and must not be overridden"
    check_complete_and_in_order(result, backend, FOUR)
    assert "HAZEL_TTS_CONCURRENCY=1 is not used: TTS_CONCURRENT_REQUESTS=2" in b.stderr
    assert "tts-concurrency(" not in b.stderr


async def test_an_explicit_upstream_option_wins_over_the_extra(bridge, backend) -> None:
    args = [sys.executable, "-m", "wyoming_openai_hazel", "--tts-concurrent-requests", "2"]
    b = await bridge(args=args, HAZEL_TTS_CONCURRENCY="1")
    result = await b.client().synthesize(" ".join(FOUR))
    assert backend.tts_max_in_flight == 2
    check_complete_and_in_order(result, backend, FOUR)
    assert "HAZEL_TTS_CONCURRENCY=1 is not used" in b.stderr


@pytest.mark.parametrize("bad", ["0", "-1", "two", "1.5"])
async def test_a_bad_value_is_reported_and_upstreams_default_is_used(bridge, backend, bad) -> None:
    b = await bridge(HAZEL_TTS_CONCURRENCY=bad)
    result = await b.client().synthesize(" ".join(SEVEN))
    assert backend.tts_max_in_flight == 3
    check_complete_and_in_order(result, backend, SEVEN)
    assert "HAZEL_TTS_CONCURRENCY=" in b.stderr, "the bad value was not reported"
    assert "is applied" not in b.stderr and "TTS_CONCURRENT_REQUESTS=" not in b.stderr


async def test_two_connections_at_once_share_the_limit_on_upstreams_that_share_it(bridge, backend) -> None:
    """With limit 2, 0.10.0 and later allow 2 requests in all; before that each connection had its own 2."""
    b = await bridge(HAZEL_TTS_CONCURRENCY="2")
    first, second = await asyncio.gather(b.client().synthesize(" ".join(FOUR)), b.client().synthesize(" ".join(FOUR)))
    assert backend.tts_max_in_flight == (2 if UPSTREAM_SHARES_LIMITS else 4)
    assert first.pcm == second.pcm == expected_pcm(backend, FOUR)


def test_the_extra_sets_upstreams_setting_only_when_it_is_asked_for_and_not_already_set() -> None:
    config = HazelConfig.from_env({"HAZEL_TTS_CONCURRENCY": "4"})

    environ: dict[str, str] = {}
    assert apply_tts_concurrency(config, environ, []) == (True, "HAZEL_TTS_CONCURRENCY=4 is applied as "
                                                          "TTS_CONCURRENT_REQUESTS=4 (upstream's own name for it)")
    assert environ == {"TTS_CONCURRENT_REQUESTS": "4"}

    environ = {"TTS_CONCURRENT_REQUESTS": "2"}
    applied, line = apply_tts_concurrency(config, environ, [])
    assert not applied and "TTS_CONCURRENT_REQUESTS=2" in line and environ == {"TTS_CONCURRENT_REQUESTS": "2"}

    environ = {"TTS_CONCURRENT_REQUESTS": " \n"}        # blank counts as unset, as it does for upstream
    assert apply_tts_concurrency(config, environ, [])[0] and environ == {"TTS_CONCURRENT_REQUESTS": "4"}

    for given in (["--tts-concurrent-requests", "2"], ["--tts-concurrent-requests=2"]):
        environ = {}
        assert not apply_tts_concurrency(config, environ, given)[0] and environ == {}

    for unset in ({}, {"HAZEL_TTS_CONCURRENCY": "nonsense"}, {"HAZEL_TTS_CONCURRENCY": "0"}):
        environ = {}
        assert apply_tts_concurrency(HazelConfig.from_env(unset), environ, []) is None and environ == {}


async def test_without_the_setting_upstreams_limit_of_three_applies(bridge, backend) -> None:
    b = await bridge()
    result = await b.client().synthesize(" ".join(SEVEN))
    assert backend.tts_max_in_flight == 3
    check_complete_and_in_order(result, backend, SEVEN)
    assert "tts-concurrency" not in b.stderr


async def test_without_the_setting_the_bridge_behaves_exactly_like_the_stock_bridge(bridge, backend) -> None:
    ours = await (await bridge()).client().synthesize(" ".join(FOUR))
    ours_in_flight = backend.tts_max_in_flight
    backend.reset()
    stock = await (await bridge(args=[sys.executable, "-m", "wyoming_openai"])).client().synthesize(" ".join(FOUR))
    assert backend.tts_max_in_flight == ours_in_flight > 1
    assert ours.pcm == stock.pcm
    # Not the chunk sizes or count: since wyoming_openai 0.8.0 a sentence that finished before playback reached it is
    # sent as one joined chunk, one still running is relayed in 2048-byte reads, and which happens is a timing race.
    assert _without_repeated_chunks(ours.event_types) == _without_repeated_chunks(stock.event_types)


def _without_repeated_chunks(types: list[str]) -> list[str]:
    """The event sequence with each run of consecutive audio-chunk events counted once."""
    return [t for i, t in enumerate(types) if not (t == "audio-chunk" and i and types[i - 1] == "audio-chunk")]
