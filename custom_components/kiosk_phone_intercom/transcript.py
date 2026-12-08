"""Turn a saved announcement into text with a Whisper speech-to-text entity."""
import logging
import struct

from homeassistant.components.stt import (
    AudioBitRates,
    AudioChannels,
    AudioCodecs,
    AudioFormats,
    AudioSampleRates,
    SpeechMetadata,
    SpeechResultState,
    async_get_speech_to_text_engine,
)

_LOGGER = logging.getLogger(__name__)


def wav_bytes(pcm, rate=16000):
    """Wrap raw little-endian PCM16 mono in a WAV container."""
    header = struct.pack(
        '<4sI4s4sIHHIIHH4sI',
        b'RIFF', 36 + len(pcm), b'WAVE', b'fmt ', 16, 1, 1,
        rate, rate * 2, 2, 16, b'data', len(pcm))
    return header + pcm


def _language(engine, preferred):
    languages = list(getattr(engine, 'supported_languages', None) or [])
    preferred = preferred or 'en'
    if not languages or preferred in languages:
        return preferred
    short = preferred.split('-')[0]
    return next((item for item in languages if item == short or str(item).startswith(short)), languages[0])


async def transcribe_pcm(hass, entity_id, pcm):
    """Return the transcript, or an empty string when Whisper cannot take the audio."""
    if not entity_id or not pcm:
        return ''
    engine = async_get_speech_to_text_engine(hass, entity_id)
    if engine is None:
        _LOGGER.warning('Speech-to-text entity %s is not available', entity_id)
        return ''
    metadata = SpeechMetadata(
        language=_language(engine, getattr(hass.config, 'language', None)),
        format=AudioFormats.WAV,
        codec=AudioCodecs.PCM,
        bit_rate=AudioBitRates.BITRATE_16,
        sample_rate=AudioSampleRates.SAMPLERATE_16000,
        channel=AudioChannels.CHANNEL_MONO,
    )
    if hasattr(engine, 'check_metadata') and not engine.check_metadata(metadata):
        _LOGGER.warning('Speech-to-text entity %s does not accept 16 kHz mono PCM', entity_id)
        return ''

    async def chunks():
        yield wav_bytes(pcm)

    if hasattr(engine, 'internal_async_process_audio_stream'):
        result = await engine.internal_async_process_audio_stream(metadata, chunks())
    else:
        result = await engine.async_process_audio_stream(metadata, chunks())
    if getattr(result, 'result', None) != SpeechResultState.SUCCESS:
        return ''
    return (result.text or '').strip()
