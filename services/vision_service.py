import json
import logging
import re
from typing import List, Tuple
from openai import AsyncOpenAI
from config import settings

logger = logging.getLogger("vision_service")

_REFUSAL_RE = re.compile(
    r"(n[aã]o\s+consigo\s+(analisar|visualizar|ver|abrir|ler)|unable\s+to\s+(view|analyze|read)|cannot\s+(view|analyze|see))",
    re.IGNORECASE,
)


def _detect_mime_type(base64_data: str, message_type: str = "imageMessage") -> str:
    if message_type == "documentMessage" or base64_data.startswith("JVBERi"):
        return "application/pdf"
    if base64_data.startswith("iVBOR"):
        return "image/png"
    if base64_data.startswith("UklGR"):
        return "image/webp"
    return "image/jpeg"


def _extract_json_block(text: str):
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip(), flags=re.IGNORECASE | re.MULTILINE).strip()
    try:
        return json.loads(cleaned)
    except Exception:
        m = re.search(r"\{[\s\S]*\}", cleaned)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                return None
    return None


class VisionService:
    def _get_candidates(self, is_pdf: bool) -> List[Tuple[AsyncOpenAI, str]]:
        candidates: List[Tuple[AsyncOpenAI, str]] = []
        if settings.OPENROUTER_API_KEY:
            or_client = AsyncOpenAI(
                base_url="https://openrouter.ai/api/v1",
                api_key=settings.OPENROUTER_API_KEY,
                default_headers={
                    "HTTP-Referer": "https://proia.com.br",
                    "X-Title": "ProIA Delivery Agent",
                },
            )
            primary_or = settings.FALLBACK_MODEL_NAME or "google/gemini-3.7-flash"
            candidates.append((or_client, primary_or))
            if primary_or != "google/gemini-2.5-flash":
                candidates.append((or_client, "google/gemini-2.5-flash"))
            if not is_pdf:
                candidates.append((or_client, "openai/gpt-4o-mini"))
        if settings.OPENAI_API_KEY and not is_pdf:
            oa_client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)
            candidates.append((oa_client, "gpt-4o-mini"))
        return candidates

    async def analyze_image_or_receipt(self, base64_data: str, user_caption: str = "", message_type: str = "imageMessage") -> str:
        """
        Analisa imagens/PDFs enviados pelo cliente (WhatsApp ou WebChat):
        - Se for comprovante PIX: extrai valor, recebedor e status em JSON limpo.
        - Se o primeiro modelo recusar ou falhar, tenta automaticamente o próximo modelo com visão.
        """
        prompt = (
            "Analise este arquivo enviado pelo cliente de um restaurante delivery.\n"
            f"Mensagem/Legenda do cliente: '{user_caption}'.\n\n"
            "INSTRUÇÕES:\n"
            "1. Se for um COMPROVANTE DE PAGAMENTO PIX (ou transferência/pagamento), responda APENAS um JSON válido sem markdown:\n"
            '{"tipo": "comprovante_pix", "valor": 70.00, "recebedor": "Nome", "status": "sucesso"}\n\n'
            "2. Se NÃO for comprovante (ex: foto de produto, comida, endereço ou dúvida), responda de forma natural, simpática e objetiva em Português descrevendo o que há na imagem."
        )

        clean_b64 = base64_data.split(",", 1)[1] if "," in (base64_data or "") else (base64_data or "")
        mime_type = _detect_mime_type(clean_b64, message_type)
        is_pdf = mime_type == "application/pdf"
        candidates = self._get_candidates(is_pdf)

        if not candidates:
            logger.error("Nenhum cliente de visão configurado (OPENROUTER_API_KEY/OPENAI_API_KEY ausentes).")
            return "[Cliente enviou um comprovante/imagem, mas o serviço de visão está indisponível. Peça para confirmar o valor pago e prossiga com o pedido marcando 'PIX (conferir comprovante)'.]"

        content = [
            {"type": "text", "text": prompt},
            {
                "type": "image_url",
                "image_url": {"url": f"data:{mime_type};base64,{clean_b64}"},
            },
        ]

        last_err = None
        for client, model_name in candidates:
            try:
                response = await client.chat.completions.create(
                    model=model_name,
                    messages=[{"role": "user", "content": content}],
                    temperature=0.1,
                    max_tokens=512,
                )
                result_text = (response.choices[0].message.content or "").strip()
                if not result_text or _REFUSAL_RE.search(result_text):
                    logger.warning(f"[Vision] Modelo {model_name} recusou/retornou vazio: {result_text[:120]}")
                    continue

                data = _extract_json_block(result_text)
                if isinstance(data, dict) and data.get("tipo") == "comprovante_pix":
                    return (
                        f"[Cliente enviou um comprovante PIX validado. "
                        f"Tipo: comprovante_pix, Valor: R$ {data.get('valor')}, "
                        f"Recebedor: {data.get('recebedor')}, Status: {data.get('status')}]"
                    )

                if user_caption:
                    return f"[Análise da Imagem: {result_text}. Pergunta do cliente: '{user_caption}']"
                return f"[Análise da Imagem: {result_text}]"
            except Exception as e:
                last_err = e
                logger.warning(f"[Vision] Falha no modelo {model_name}: {e}")
                continue

        logger.error(f"Todos os modelos de visão falharam ao ler imagem/PDF (mime={mime_type}): {last_err}")
        return (
            "[Cliente enviou uma imagem/comprovante neste chat, mas o leitor automático não conseguiu decodificar o arquivo. "
            "NÃO bloqueie o pedido: agradeça o envio, crie o pedido imediatamente com forma_pagamento='PIX (conferir comprovante)' "
            "e informe nas observações que o cliente anexou comprovante para a loja conferir.]"
        )


vision_service = VisionService()
