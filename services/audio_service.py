import base64
import logging
from typing import Optional
from openai import AsyncOpenAI
from config import settings

logger = logging.getLogger("audio_service")

class AudioService:
    def get_client(self):
        api_key = settings.OPENROUTER_API_KEY or settings.OPENAI_API_KEY
        return AsyncOpenAI(
            base_url="https://openrouter.ai/api/v1",
            api_key=api_key,
            default_headers={
                "HTTP-Referer": "https://proia.com.br",
                "X-Title": "ProIA Delivery Audio Agent"
            }
        )

    @staticmethod
    def _detect_audio_format(raw_b64: str) -> str:
        """Detecta o formato real do áudio pelos magic bytes (ogg, mp3, wav, mp4/m4a)."""
        try:
            header = base64.b64decode(raw_b64[:64] + "===", validate=False)
            if header.startswith(b"OggS"):
                return "ogg"
            if header.startswith(b"RIFF") and b"WAVE" in header[:16]:
                return "wav"
            if header.startswith(b"ID3") or (len(header) >= 2 and header[0] == 0xFF and (header[1] & 0xE0) == 0xE0):
                return "mp3"
            if b"ftyp" in header[:16]:
                return "m4a"
        except Exception:
            pass
        return "ogg"

    async def transcribe_audio_base64(self, base64_audio: str) -> Optional[str]:
        """
        Transcreve mensagem de áudio do WhatsApp usando formato multimodal oficial input_audio via OpenRouter.
        """
        if not base64_audio:
            return None

        # Limpar cabeçalho data:audio/...;base64, se existir
        clean_b64 = base64_audio.split(",", 1)[1].strip() if "," in base64_audio else base64_audio.strip()
        if not clean_b64:
            return None

        audio_fmt = self._detect_audio_format(clean_b64)
        client = self.get_client()

        content = [
            {
                "type": "text",
                "text": "Transcreva o áudio a seguir exatamente como falado pelo usuário em português. Retorne APENAS o texto falado, sem introdução, sem explicações e sem aspas.",
            },
            {
                "type": "input_audio",
                "input_audio": {
                    "data": clean_b64,
                    "format": audio_fmt,
                },
            },
        ]

        models_to_try = [
            "google/gemini-2.5-flash",
            settings.FALLBACK_MODEL_NAME or "google/gemini-3.7-flash",
        ]
        # Remove duplicatas preservando ordem
        seen = set()
        unique_models = [m for m in models_to_try if m and not (m in seen or seen.add(m))]

        for model_name in unique_models:
            try:
                response = await client.chat.completions.create(
                    model=model_name,
                    messages=[{"role": "user", "content": content}],
                    temperature=0.0,
                )
                text = (
                    response.choices[0].message.content.strip()
                    if response.choices and response.choices[0].message.content
                    else ""
                )
                if text:
                    logger.info(f"Transcrição de áudio ({audio_fmt}, {model_name}) concluída: '{text[:120]}'")
                    return text
            except Exception as e:
                logger.error(f"Erro ao transcrever áudio com {model_name} (fmt={audio_fmt}): {e}")

        return None

    async def transcribe_audio(self, base64_audio: str) -> Optional[str]:
        """Alias para garantir compatibilidade com chamadas no main.py"""
        return await self.transcribe_audio_base64(base64_audio)

audio_service = AudioService()
