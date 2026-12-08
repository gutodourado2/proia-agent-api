import base64
import logging
from typing import Optional
import httpx
from config import settings

logger = logging.getLogger("audio_service")


class AudioService:
    def __init__(self):
        self.last_error: str = ""

    @staticmethod
    def _detect_audio_format(raw_b64: str) -> str:
        """Detecta o formato real do áudio pelos magic bytes (ogg, mp3, wav, m4a)."""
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
        Transcreve mensagem de áudio do WhatsApp usando OpenRouter (input_audio direto via HTTP)
        com cascata de modelos Gemini áudio-nativos + fallback OpenAI Whisper se configurado.
        """
        self.last_error = ""
        if not base64_audio:
            self.last_error = "base64_audio vazio"
            return None

        clean_b64 = base64_audio.split(",", 1)[1].strip() if "," in base64_audio else base64_audio.strip()
        if not clean_b64:
            self.last_error = "base64_audio vazio apos strip"
            return None

        audio_fmt = self._detect_audio_format(clean_b64)
        or_key = (settings.OPENROUTER_API_KEY or "").strip().strip('"\'')
        errors = []

        if or_key:
            headers = {
                "Authorization": f"Bearer {or_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://proia.com.br",
                "X-Title": "ProIA Delivery Audio Agent",
            }
            content = [
                {
                    "type": "text",
                    "text": "Transcreva exatamente o que a pessoa falou neste áudio em português do Brasil. Retorne APENAS o texto falado, sem aspas e sem comentários.",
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
                settings.FALLBACK_MODEL_NAME or "google/gemini-3.7-flash",
                "google/gemini-3.6-flash",
                "google/gemini-2.5-flash-lite",
            ]
            seen = set()
            unique_models = [m for m in models_to_try if m and not (m in seen or seen.add(m))]

            async with httpx.AsyncClient(timeout=30.0) as client:
                for model_name in unique_models:
                    try:
                        res = await client.post(
                            "https://openrouter.ai/api/v1/chat/completions",
                            headers=headers,
                            json={
                                "model": model_name,
                                "messages": [{"role": "user", "content": content}],
                                "temperature": 0.0,
                            },
                        )
                        if res.status_code < 300:
                            data = res.json()
                            choices = data.get("choices") or []
                            msg_content = ((choices[0].get("message") or {}).get("content") or "") if choices else ""
                            text = str(msg_content).strip()
                            if text:
                                logger.info(f"Transcrição de áudio ({audio_fmt}, {model_name}) concluída: '{text[:120]}'")
                                return text
                            errors.append(f"{model_name}: resposta vazia")
                        else:
                            err_snip = res.text[:220]
                            errors.append(f"{model_name} HTTP {res.status_code}: {err_snip}")
                            logger.error(f"OpenRouter áudio {model_name} HTTP {res.status_code}: {err_snip}")
                    except Exception as e:
                        errors.append(f"{model_name} exc: {e}")
                        logger.error(f"Exceção OpenRouter áudio ({model_name}): {e}")

        # Fallback: OpenAI Whisper se OPENAI_API_KEY estiver configurada
        oai_key = (settings.OPENAI_API_KEY or "").strip().strip('"\'')
        if oai_key:
            try:
                audio_bytes = base64.b64decode(clean_b64)
                async with httpx.AsyncClient(timeout=30.0) as client:
                    res = await client.post(
                        "https://api.openai.com/v1/audio/transcriptions",
                        headers={"Authorization": f"Bearer {oai_key}"},
                        data={"model": "whisper-1", "language": "pt"},
                        files={"file": (f"audio.{audio_fmt}", audio_bytes, f"audio/{audio_fmt}")},
                    )
                    if res.status_code < 300:
                        text = str((res.json() or {}).get("text") or "").strip()
                        if text:
                            logger.info(f"Transcrição Whisper fallback concluída: '{text[:120]}'")
                            return text
                    errors.append(f"whisper HTTP {res.status_code}: {res.text[:180]}")
            except Exception as e:
                errors.append(f"whisper exc: {e}")
                logger.error(f"Erro Whisper fallback: {e}")

        self.last_error = " | ".join(errors) if errors else "sem chave de API configurada"
        return None

    async def transcribe_audio(self, base64_audio: str) -> Optional[str]:
        """Alias para garantir compatibilidade com chamadas no main.py"""
        return await self.transcribe_audio_base64(base64_audio)


audio_service = AudioService()
