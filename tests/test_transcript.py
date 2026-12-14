"""Optional Whisper transcription of a saved announcement."""
from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.components.stt import SpeechResult, SpeechResultState

from custom_components.kiosk_phone_intercom.transcript import transcribe_pcm, wav_bytes


class Engine:
    supported_languages = ['en']

    def check_metadata(self, metadata):
        return metadata.sample_rate == 16000

    async def async_process_audio_stream(self, metadata, stream):
        chunks = [chunk async for chunk in stream]
        assert chunks[0].startswith(b'RIFF')
        return SpeechResult(' Dinner is ready ', SpeechResultState.SUCCESS)


def hass():
    return SimpleNamespace(config=SimpleNamespace(language='en'))


def test_wav_header_describes_16khz_mono_pcm():
    wav = wav_bytes(b'\x01\x00\xff\x7f')
    assert wav[20:22] == b'\x01\x00' and wav[22:24] == b'\x01\x00'
    assert wav[24:28] == (16000).to_bytes(4, 'little')


async def test_transcript_uses_the_configured_engine():
    with patch('custom_components.kiosk_phone_intercom.transcript.async_get_speech_to_text_engine', return_value=Engine()):
        assert await transcribe_pcm(hass(), 'stt.whisper', b'\x01\x00') == 'Dinner is ready'


async def test_transcript_stays_empty_when_whisper_rejects_the_audio():
    engine = Engine()
    engine.check_metadata = lambda metadata: False
    with patch('custom_components.kiosk_phone_intercom.transcript.async_get_speech_to_text_engine', return_value=engine):
        assert await transcribe_pcm(hass(), 'stt.whisper', b'\x01\x00') == ''


async def test_transcript_stays_empty_when_the_engine_is_missing():
    with patch('custom_components.kiosk_phone_intercom.transcript.async_get_speech_to_text_engine', return_value=None):
        assert await transcribe_pcm(hass(), 'stt.whisper', b'\x01\x00') == ''


async def test_transcript_stays_empty_when_the_engine_raises():
    engine = Engine()

    async def boom(metadata, stream):
        raise RuntimeError('engine exploded')

    engine.async_process_audio_stream = boom
    with patch('custom_components.kiosk_phone_intercom.transcript.async_get_speech_to_text_engine', return_value=engine):
        assert await transcribe_pcm(hass(), 'stt.whisper', b'\x01\x00') == ''


async def test_transcript_stays_empty_when_the_engine_hangs(monkeypatch):
    import asyncio
    monkeypatch.setattr('custom_components.kiosk_phone_intercom.transcript.TRANSCRIBE_TIMEOUT', 0.01)
    engine = Engine()

    async def hang(metadata, stream):
        await asyncio.Event().wait()

    engine.async_process_audio_stream = hang
    with patch('custom_components.kiosk_phone_intercom.transcript.async_get_speech_to_text_engine', return_value=engine):
        assert await transcribe_pcm(hass(), 'stt.whisper', b'\x01\x00') == ''


def test_language_prefers_exact_match_over_prefix():
    from custom_components.kiosk_phone_intercom.transcript import _language
    engine = SimpleNamespace(supported_languages=['fil', 'fi', 'en-US'])
    assert _language(engine, 'fi') == 'fi'
    assert _language(engine, 'en') == 'en-US'
    assert _language(engine, 'en-us') == 'en-US'
    # 'fi' must not prefix-match 'fil' when Finnish itself is unavailable.
    engine = SimpleNamespace(supported_languages=['fil', 'en'])
    assert _language(engine, 'fi') == 'fil'  # falls back to first supported
    engine = SimpleNamespace(supported_languages=['en', 'fil'])
    assert _language(engine, 'fi') == 'en'
