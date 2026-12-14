"""Turn a saved announcement into text with a Whisper speech-to-text entity."""
import asyncio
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
TRANSCRIBE_TIMEOUT = 20


def wav_bytes(pcm, rate=16000):
    """Wrap raw little-endian PCM16 mono in a WAV container."""
    header = struct.pack(
        '<4sI4s4sIHHIIHH4sI',
        b'RIFF', 36 + len(pcm), b'WAVE', b'fmt ', 16, 1, 1,
        rate, rate * 2, 2, 16, b'data', len(pcm))
    return header + pcm


def _language(engine, preferred):
    languages = [str(item) for item in getattr(engine, 'supported_languages', None) or []]
    preferred = preferred or 'en'
    if not languages:
        return preferred
    lowered = {item.lower(): item for item in languages}
    if preferred.lower() in lowered:
        return lowered[preferred.lower()]
    short = preferred.lower().replace('_', '-').split('-')[0]
    if short in lowered:
        return lowered[short]
    # Prefix only at a language-tag boundary, so 'fi' does not match 'fil'.
    return next((item for item in languages
                 if item.lower().replace('_', '-').startswith(short + '-')), languages[0])


async def transcribe_pcm(hass, entity_id, pcm):
    """Return the transcript, or an empty string when Whisper cannot take the audio."""
    if not entity_id or not pcm:
        return ''
    try:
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

        process = (engine.internal_async_process_audio_stream
                   if hasattr(engine, 'internal_async_process_audio_stream')
                   else engine.async_process_audio_stream)
        result = await asyncio.wait_for(process(metadata, chunks()), TRANSCRIBE_TIMEOUT)
    except TimeoutError:
        _LOGGER.warning('Speech-to-text entity %s timed out', entity_id)
        return ''
    except Exception:
        _LOGGER.exception('Speech-to-text entity %s failed', entity_id)
        return ''
    if getattr(result, 'result', None) != SpeechResultState.SUCCESS:
        return ''
    return (result.text or '').strip()
