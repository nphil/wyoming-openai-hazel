"""Canary: every place where this package touches the upstream bridge still exists in the upstream version being tested.

When upstream renames or removes something we override or read, these tests fail on the NEW upstream version, before an image is
published - instead of an extra silently turning itself off in production. (The same list is checked again at every start-up by
``__main__.install``, which then falls back to the stock bridge.)
"""

from __future__ import annotations

import ast
import dataclasses
import inspect
import textwrap

import openai
import pytest
import wyoming_openai.__main__ as upstream_main
import wyoming_openai_hazel.handler as hazel_handler
from inproc import UPSTREAM_SHARES_LIMITS, build_handler
from openai import omit
from openai.resources.audio.transcriptions import AsyncTranscriptions
from wyoming_openai import handler as upstream_module
from wyoming_openai.handler import OpenAIEventHandler as STOCK
from wyoming_openai_hazel.__main__ import REQUIRED_MEMBERS, UPSTREAM_TTS_LIMIT, UPSTREAM_TTS_OPTION, install
from wyoming_openai_hazel.config import HazelConfig

# Set by upstream's __init__ (or assigned by us); the extras read or replace them.
INSTANCE_ATTRIBUTES = ("_wyoming_info", "_stt_client", "_stt_temperature", "_stt_prompt", "_wav_buffer", "_audio_stream")
# Only on wyoming_openai 0.10.0 and later (see test_the_shared_speech_to_text_limit_is_where_the_early_request_looks_for_it).
NEWER_UPSTREAM_ATTRIBUTES = ("_stt_limit",)
# What the early request reads of the audio stream upstream keeps between audio-start and audio-stop.
AUDIO_STREAM_FIELDS = {"model", "language", "realtime", "streaming", "failed"}
# What the early request passes to the OpenAI client.
EARLY_REQUEST_ARGUMENTS = ("file", "model", "language", "temperature", "prompt", "response_format", "extra_body")


@pytest.fixture
def stock_instance() -> STOCK:
    return build_handler(stock=True)


def test_every_method_we_override_exists_upstream() -> None:
    missing = [name for name in REQUIRED_MEMBERS if not callable(getattr(STOCK, name, None))]
    assert not missing, f"upstream OpenAIEventHandler lost {missing}"


def test_every_attribute_we_read_or_replace_exists_on_an_upstream_handler(stock_instance) -> None:
    missing = [name for name in INSTANCE_ATTRIBUTES if not hasattr(stock_instance, name)]
    assert not missing, f"upstream handler instances no longer have {missing}"


def test_nothing_is_read_from_upstream_that_the_lists_above_do_not_cover(stock_instance) -> None:
    """Parse our handler's source: every ``self.<name>`` / ``super().<name>`` must be ours or exist on the upstream handler.

    This keeps the lists above honest - a new line of code that reads another upstream attribute is checked automatically.
    """
    tree = ast.parse(textwrap.dedent(inspect.getsource(hazel_handler)))
    used: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            base = node.value
            is_self = isinstance(base, ast.Name) and base.id == "self"
            is_super = isinstance(base, ast.Call) and isinstance(base.func, ast.Name) and base.func.id == "super"
            if is_self or is_super:
                used.add(node.attr)
    ours = set(vars(hazel_handler.HazelEventHandler)) | {name for name in used if name.startswith(("_hazel", "hazel"))}
    from_upstream = sorted(used - ours - set(NEWER_UPSTREAM_ATTRIBUTES))
    assert from_upstream, "the scan found nothing - it is broken"
    missing = [name for name in from_upstream if not hasattr(stock_instance, name)]
    assert not missing, f"the handler uses {missing}, which upstream no longer has"
    # The two lists above must at least include what the scan found for the attributes (methods are covered by REQUIRED_MEMBERS).
    unlisted = [name for name in from_upstream
                if not callable(getattr(STOCK, name, None)) and name not in INSTANCE_ATTRIBUTES]
    assert not unlisted, f"add {unlisted} to INSTANCE_ATTRIBUTES"


def test_the_audio_stream_state_has_the_fields_the_early_request_reads() -> None:
    fields = {field.name for field in dataclasses.fields(upstream_module._AudioStreamState)}
    assert AUDIO_STREAM_FIELDS <= fields, f"upstream's audio stream state lost {sorted(AUDIO_STREAM_FIELDS - fields)}"


def test_the_shared_speech_to_text_limit_is_where_the_early_request_looks_for_it(stock_instance) -> None:
    assert hazel_handler.UPSTREAM_HAS_STT_LIMIT is UPSTREAM_SHARES_LIMITS
    if UPSTREAM_SHARES_LIMITS:
        limit = stock_instance._stt_limit
        assert isinstance(limit.limit, int) and callable(limit.acquire)


def test_the_upstream_names_of_the_text_to_speech_limit_exist() -> None:
    """HAZEL_TTS_CONCURRENCY works by setting upstream's own variable, which only helps while upstream still reads it."""
    source = inspect.getsource(upstream_main)
    assert UPSTREAM_TTS_OPTION in source and f'"{UPSTREAM_TTS_LIMIT}"' in source


def _assigned_keys(source: str, variable: str) -> set[str]:
    """The string keys of the one dict literal assigned to ``variable`` in ``source``, plus those added as ``variable["key"] = ...``.

    Together these are the keyword arguments of a request that is built in a dict first.
    """
    tree = ast.parse(textwrap.dedent(source))
    literals, added = [], set()
    for node in ast.walk(tree):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        for target in targets:
            if isinstance(target, ast.Name) and target.id == variable and isinstance(node.value, ast.Dict):
                literals.append({key.value for key in node.value.keys if isinstance(key, ast.Constant)})
            elif (isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name) and target.value.id == variable
                  and isinstance(target.slice, ast.Constant)):
                added.add(target.slice.value)
    assert len(literals) == 1, f"expected one dict literal assigned to {variable!r}, found {len(literals)}"
    return literals[0] | added


def test_the_early_request_has_the_same_arguments_as_upstreams_own_request() -> None:
    """If upstream starts sending another field with its transcription request, the early request would lack it.

    Upstream builds the request in whichever of its methods handles audio-stop (it moved between releases), so the whole module
    is searched for the one place that builds it.
    """
    upstream_keys = _assigned_keys(inspect.getsource(upstream_module), "transcription_kwargs")
    our_source = inspect.getsource(hazel_handler.HazelEventHandler._early_request)
    our_keys = _assigned_keys(our_source, "kwargs")
    # "stream" is left out of the early request on purpose: streaming models never take the early path.
    # "languages" is added only when set; upstream sends omit otherwise, which is the same as leaving it out.
    assert our_keys - {"languages"} == upstream_keys - {"stream", "languages"}
    if "languages" in upstream_keys:
        assert "languages" in our_keys


def test_the_installed_openai_sdk_accepts_what_we_pass() -> None:
    assert isinstance(omit, openai.Omit)
    parameters = inspect.signature(AsyncTranscriptions.create).parameters
    missing = [name for name in EARLY_REQUEST_ARGUMENTS if name not in parameters]
    assert not missing, f"openai.audio.transcriptions.create no longer accepts {missing}"
    assert openai.DEFAULT_MAX_RETRIES >= 0   # the failure tests derive the number of attempts from it


# ----- the swap itself ---------------------------------------------------------------------------------------------------
@pytest.fixture
def pristine_upstream(monkeypatch: pytest.MonkeyPatch):
    """Whatever a test does to ``wyoming_openai.handler.OpenAIEventHandler`` is undone afterwards."""
    monkeypatch.setattr(upstream_module, "OpenAIEventHandler", STOCK)
    return upstream_module


def test_make_handler_class_binds_the_config_and_builds_working_handlers() -> None:
    config = HazelConfig(tts_concurrency=2)
    cls = hazel_handler.make_handler_class(config)
    assert cls.hazel is config and issubclass(cls, STOCK)
    assert hazel_handler.HazelEventHandler.hazel is not config           # the shared base class is not touched
    other = hazel_handler.make_handler_class(HazelConfig(tts_concurrency=5))
    assert other.hazel.tts_concurrency == 5 and cls.hazel.tts_concurrency == 2


def test_install_swaps_in_the_handler_and_reports_the_active_extras(pristine_upstream) -> None:
    config = HazelConfig(early_stt=True, tts_concurrency=2)
    assert install(config) == config.active()
    installed = pristine_upstream.OpenAIEventHandler
    assert installed is not STOCK and installed.hazel is config and issubclass(installed, STOCK)


def test_install_twice_in_one_process_replaces_the_extras_instead_of_stacking_them(pristine_upstream) -> None:
    first, second = HazelConfig(tts_concurrency=1), HazelConfig(tts_concurrency=2)
    install(first)
    install(second)
    installed = pristine_upstream.OpenAIEventHandler
    assert installed.hazel is second
    assert installed.__mro__[1] is hazel_handler.HazelEventHandler, "a handler layer was stacked on a handler layer"
    assert installed.__mro__[2] is STOCK
    install(first)                                    # and again, back to the first settings
    assert pristine_upstream.OpenAIEventHandler.hazel is first
    assert pristine_upstream.OpenAIEventHandler.__mro__[2] is STOCK


def test_install_refuses_when_upstream_lost_a_member_and_leaves_upstream_alone(pristine_upstream, monkeypatch) -> None:
    monkeypatch.delattr(STOCK, "_apply_plural_stt_languages")
    with pytest.raises(RuntimeError, match="_apply_plural_stt_languages"):
        install(HazelConfig())
    assert pristine_upstream.OpenAIEventHandler is STOCK


def test_install_refuses_when_the_upstream_class_is_not_the_one_we_were_built_for(pristine_upstream) -> None:
    class Impostor(STOCK):
        pass

    pristine_upstream.OpenAIEventHandler = Impostor
    with pytest.raises(RuntimeError, match="not the class"):
        install(HazelConfig())
    assert pristine_upstream.OpenAIEventHandler is Impostor
