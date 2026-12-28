import re
import hmac
import json
import time
import random
import asyncio
import traceback
import logging
from urllib.parse import quote
from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta
import httpx
from typing import Dict, Any, List
from fastapi import FastAPI, BackgroundTasks, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from config import settings
from services.supabase_service import supabase_service
from services.evolution_service import evolution_service
from services.vision_service import vision_service
from services.audio_service import audio_service
from services.agent_service import agent_service
from services.tts_service import tts_service
from services.watchdog_service import watchdog_service

async def forward_webhook_to_n8n(body: Dict[str, Any]):
    webhooks = [url for url in [settings.N8N_FORWARD_WEBHOOK_URL, settings.N8N_SECONDARY_FORWARD_WEBHOOK_URL] if url]
    if not webhooks:
        return
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    async with httpx.AsyncClient(timeout=10.0, headers=headers) as client:
        for target_url in webhooks:
            try:
                res = await client.post(target_url, json=body)
                if res.status_code != 200:
                    await supabase_service.registrar_log("WARN", f"n8n webhook ({target_url}) respondeu status {res.status_code}: {res.text[:200]}")
            except Exception as e:
                logger.error(f"Erro ao repassar webhook para n8n ({target_url}): {e}")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("proia_agent_api")

@asynccontextmanager
async def lifespan(_app: FastAPI):
    watchdog_service.configure(
        process_callback=process_whatsapp_message,
        processed_cache=PROCESSED_MESSAGE_CACHE,
    )
    await watchdog_service.start()
    try:
        yield
    finally:
        await watchdog_service.stop()


app = FastAPI(
    title="ProIA Delivery Agent API",
    version="2.2.0",
    description="Microservico de Agente Inteligente de Delivery (WhatsApp + ProIA WebChat em Tempo Real)",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://pedir.proia.com.br",
        "https://gestao.proia.com.br",
        "http://localhost:3000",
        "http://localhost:5173",
        "http://127.0.0.1:5500",
    ],
    allow_origin_regex=r"^https://([a-z0-9-]+\.)?(proia\.com\.br|pages\.dev)$",
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Webchat-Secret", "X-Client-IP"],
)

# 🔒 Estruturas de controle de concorrência, idempotência e anti-loop
active_locks: Dict[str, asyncio.Lock] = {}
PROCESSED_MESSAGE_CACHE: Dict[str, float] = {}
SESSION_MESSAGE_TIMESTAMPS: Dict[str, List[float]] = {}
SESSION_MESSAGE_TEXTS: Dict[str, List[str]] = {}
SO_LINK_COOLDOWN: Dict[str, float] = {}

BOT_AUTO_REPLY_MARKERS = (
    "mensagem automática",
    "mensagem automatica",
    "atendimento automático",
    "atendimento automatico",
    "ausente no momento",
    "não estamos disponíveis no momento",
    "nao estamos disponiveis no momento",
)


def _extract_text_from_message_obj(message_obj: Dict[str, Any], caption: str = "") -> str:
    """Extrai texto de qualquer envelope comum do Baileys/Evolution API v2."""
    if not isinstance(message_obj, dict):
        return caption or ""

    # Desembrulha mensagens efêmeras / viewOnce / documentWithCaption se presentes
    for wrapper_key in ("ephemeralMessage", "viewOnceMessage", "viewOnceMessageV2", "documentWithCaptionMessage"):
        wrapped = message_obj.get(wrapper_key)
        if isinstance(wrapped, dict) and isinstance(wrapped.get("message"), dict):
            nested = _extract_text_from_message_obj(wrapped["message"], caption=caption)
            if nested:
                return nested

    direct_text = (
        message_obj.get("conversation")
        or (message_obj.get("extendedTextMessage") or {}).get("text")
        or (message_obj.get("buttonsResponseMessage") or {}).get("selectedDisplayText")
        or (message_obj.get("listResponseMessage") or {}).get("title")
        or (message_obj.get("templateButtonReplyMessage") or {}).get("selectedDisplayText")
        or ""
    )
    if direct_text and str(direct_text).strip():
        return str(direct_text).strip()

    # Interactive / Native flow responses
    interactive = message_obj.get("interactiveResponseMessage") or {}
    if isinstance(interactive, dict):
        body_text = (interactive.get("body") or {}).get("text")
        native_params = (interactive.get("nativeFlowResponseMessage") or {}).get("paramsJson")
        if body_text and str(body_text).strip():
            return str(body_text).strip()
        if native_params and str(native_params).strip():
            return str(native_params).strip()

    # Template messages (hydratedTemplate / fourRowTemplate)
    template_msg = message_obj.get("templateMessage") or {}
    if isinstance(template_msg, dict):
        hydrated = template_msg.get("hydratedTemplate") or template_msg.get("hydratedFourRowTemplate") or {}
        if isinstance(hydrated, dict):
            tpl_text = hydrated.get("hydratedContentText") or hydrated.get("hydratedTitleText") or ""
            if tpl_text and str(tpl_text).strip():
                return str(tpl_text).strip()

    return str(caption).strip() if caption else ""


async def _humanize_reply_delay(instance: str, remote_jid: str, text: str, started_monotonic: float) -> None:
    """
    Aplica ritmo humano (Human Pacing) proporcional ao tamanho da resposta + variação aleatória,
    mantendo o indicador 'digitando...' ativo para evitar padrão robótico instantâneo perante a Meta.
    """
    text_len = len(text or "")
    base_target = 2.6 + min(text_len / 65.0, 4.2)
    target_total = base_target + random.uniform(0.3, 1.4)
    elapsed = time.monotonic() - started_monotonic
    remaining = target_total - elapsed
    if remaining > 0.35:
        try:
            await evolution_service.send_presence(instance, remote_jid, "composing")
        except Exception:
            pass
        await asyncio.sleep(min(remaining, 7.5))


async def _send_text_with_log(instance: str, remote_jid: str, text: str, context: str = "resposta_ia") -> bool:
    """Envia mensagem pela Evolution API e registra ERROR no Supabase se falhar."""
    sent = await evolution_service.send_text_message(instance, remote_jid, text)
    if not sent:
        await supabase_service.registrar_log(
            "ERROR",
            f"Falha ao enviar texto ({context}) via Evolution API para {remote_jid} na instancia {instance}.",
            {"instance": instance, "remote_jid": remote_jid, "context": context, "preview": text[:160]},
        )
    return sent


def get_session_lock(session_id: str) -> asyncio.Lock:
    if session_id not in active_locks:
        active_locks[session_id] = asyncio.Lock()
    return active_locks[session_id]

@app.get("/health")
async def health_check():
    current_key = (settings.OPENROUTER_API_KEY or settings.OPENAI_API_KEY).strip().strip('"\'')
    masked_key = f"{current_key[:8]}...{current_key[-4:]}" if len(current_key) >= 12 else ("CONFIGURADA" if current_key else "AUSENTE")
    return {
        "status": "healthy",
        "service": "ProIA Delivery Agent API",
        "version": "2.1-multi-provider-waha-evolution",
        "evolution_url": evolution_service.base_url,
        "waha_url": evolution_service.waha_base_url or None,
        "supabase_url": settings.SUPABASE_URL,
        "llm_provider": settings.LLM_PROVIDER,
        "model_name": settings.MODEL_NAME,
        "fallback_model": settings.FALLBACK_MODEL_NAME,
        "second_fallback_model": settings.SECOND_FALLBACK_MODEL_NAME,
        "openrouter_key_status": masked_key,
        "openrouter_key_length": len(current_key),
        "openrouter_key_valid_syntax": bool(current_key.startswith("sk-or-v1-") and " " not in current_key),
        "watchdog": watchdog_service.get_status_snapshot(),
    }


@app.post("/admin/heal/{instance}")
async def admin_heal_instance(instance: str):
    """Aciona manualmente soft-restart do Baileys e reaplica blindagem do webhook sem deslogar o WhatsApp."""
    res = await watchdog_service.heal_instance(instance, reason="endpoint_admin_heal", restart_socket=True)
    return JSONResponse(status_code=200 if res.get("sucesso") else 500, content=res)


async def process_whatsapp_message(body: Dict[str, Any], source: str = "webhook"):
    msg_start_monotonic = time.monotonic()
    instance = ""
    remote_jid = ""
    empresa_id = None
    try:
        # 1. Filtro estrito de eventos: processar apenas messages.upsert
        event = str(body.get("event") or "").lower().replace("_", ".")
        if event != "messages.upsert":
            return

        data = body.get("data", {})
        key = data.get("key", {})

        remote_jid = key.get("remoteJid", "")
        remote_jid_alt = key.get("remoteJidAlt", "") or key.get("senderPn", "") or data.get("senderPn", "")
        if remote_jid_alt and "@" not in str(remote_jid_alt):
            remote_jid_alt = f"{remote_jid_alt}@s.whatsapp.net"
        if remote_jid.endswith("@lid") and remote_jid_alt and "@s.whatsapp.net" in remote_jid_alt:
            remote_jid = remote_jid_alt
        if not remote_jid or "g.us" in remote_jid or "broadcast" in remote_jid or "newsletter" in remote_jid:
            return

        message_type = data.get("messageType", "conversation")
        # Ignorar tipos que não exigem resposta (reações, edição, protocolo)
        if message_type in ["reactionMessage", "editedMessage", "protocolMessage", "reaction"]:
            return

        # 🛡️ 2. BLINDAGEM CONTRA SINCRONIZAÇÃO DE HISTÓRICO ANTIGO DO WHATSAPP:
        # Quando um aparelho conecta à Evolution API, o WhatsApp Web descarrega mensagens antigas de sincronização.
        # Mensagens enviadas há mais de 15 minutos são descartadas imediatamente.
        message_timestamp = data.get("messageTimestamp")
        if message_timestamp:
            try:
                # Extrair timestamp numérico caso venha como dict protobuf {'low': ...} ou int/str
                if isinstance(message_timestamp, dict):
                    ts_raw = float(message_timestamp.get("low", 0))
                else:
                    ts_raw = float(message_timestamp)
                
                # Se estiver em milissegundos (13 dígitos), normalizar para segundos
                if ts_raw > 10_000_000_000:
                    ts_raw = ts_raw / 1000.0

                now_ts = time.time()
                age_seconds = now_ts - ts_raw

                # Apenas descartar se for histórico antigo real (> 15 minutos / 900s)
                # Permitir folga ampla para celulares com relógio adiantado ou atrasado
                if age_seconds > 900:
                    logger.info(f"Ignorando mensagem de histórico antigo ({age_seconds:.1f}s atrás) de {remote_jid}")
                    return
                if age_seconds < -3600:
                    logger.warning(f"Timestamp futuro anômalo ({age_seconds:.1f}s). Ignorando.")
                    return
            except Exception as e_ts:
                logger.warning(f"Erro ao validar messageTimestamp: {e_ts}")

        # 🛡️ 3. BLINDAGEM DE DEDUPLICAÇÃO DE MENSAGEM (Evita processar o mesmo webhook repetido):
        message_id = key.get("id")
        if message_id:
            if message_id in PROCESSED_MESSAGE_CACHE:
                logger.info(f"Mensagem duplicada já processada ({message_id}). Ignorando.")
                return
            PROCESSED_MESSAGE_CACHE[message_id] = time.time()
            if len(PROCESSED_MESSAGE_CACHE) > 5000:
                for k in list(PROCESSED_MESSAGE_CACHE.keys())[:1000]:
                    PROCESSED_MESSAGE_CACHE.pop(k, None)

        instance_raw = body.get("instance", "")
        if isinstance(instance_raw, dict):
            instance = instance_raw.get("instanceName") or instance_raw.get("name") or ""
        else:
            instance = str(instance_raw)

        if source == "webhook" and instance:
            watchdog_service.mark_webhook_received(instance)

        # Se veio do WAHA como @lid sem telefone alternativo, tenta resolver via API de LIDs do WAHA
        if remote_jid.endswith("@lid") and instance and evolution_service.is_waha(instance):
            resolved_jid = await evolution_service.resolve_waha_lid(instance, remote_jid)
            if resolved_jid:
                remote_jid = resolved_jid

        apikey = body.get("apikey", "")
        if isinstance(apikey, dict):
            apikey = ""
        push_name = data.get("pushName", "Cliente")
        message_obj = data.get("message", {})

        # 4. Resolução da Empresa no Supabase
        empresa_data = await supabase_service.get_empresa_by_identifier(apikey, instance)
        if not empresa_data:
            await supabase_service.registrar_log("ERROR", "Empresa nao encontrada", {"apikey": apikey, "instance": instance})
            return

        phone_number = remote_jid.split('@')[0] if remote_jid else ""

        # 🛡️ INTERCEPTAÇÃO DE SEGURANÇA MODO TESTER STAGING:
        is_tester = settings.ENABLE_TESTER_MODE and (phone_number in settings.TESTER_PHONE_NUMBERS)
        if is_tester:
            empresa_data_tester = await supabase_service.get_empresa_by_identifier(str(settings.TESTER_EMPRESA_ID), "")
            if empresa_data_tester:
                empresa_data = empresa_data_tester

        empresa_id = empresa_data.get("id", 43)
        empresa_rows = empresa_data
        nome_empresa_raw = empresa_data.get("nome_empresa", "")
        
        if not push_name or push_name.strip() in ["Cantinho do Frango Assado", nome_empresa_raw, "null", "None", ""]:
            push_name = "Cliente"

        voz_agente = empresa_data.get("voz_agente", "feminina")
        session_id = f"{empresa_id}_{phone_number}"

        # 🔒 BLOQUEIO COMPLETO DE SESSÃO: Toda a lógica restante executa dentro do lock por cliente
        async with get_session_lock(session_id):
            # 5. REGRA ABSOLUTA: MENSAGEM ENVIADA MANUALMENTE PELO TELEFONE/INSTANCIA DA EMPRESA (fromMe == True)
            extracted_text = _extract_text_from_message_obj(message_obj)

            if key.get("fromMe"):
                if session_id and extracted_text:
                    await agent_service.save_message_to_history(session_id, "assistant", f"[Atendente Humano da Loja]: {extracted_text}")
                return

            # 🛡️ 6. BLINDAGEM ANTI-FLOOD / ANTI-BOT / PING-PONG INFINITO (Proteção de Custos de API):
            now_mono = time.time()
            timestamps = SESSION_MESSAGE_TIMESTAMPS.get(session_id, [])
            timestamps = [t for t in timestamps if now_mono - t < 300]
            timestamps.append(now_mono)
            SESSION_MESSAGE_TIMESTAMPS[session_id] = timestamps

            norm_msg = " ".join(extracted_text.lower().split()) if extracted_text else ""
            recent_texts = SESSION_MESSAGE_TEXTS.get(session_id, [])
            # Mantém textos alinhados à janela de 300s (armazenados como "ts|texto" ou via lista paralela)
            recent_texts = [item for item in recent_texts if now_mono - item[0] < 300]
            if norm_msg:
                recent_texts.append((now_mono, norm_msg))
            SESSION_MESSAGE_TEXTS[session_id] = recent_texts

            recent_60s = [t for t in timestamps if now_mono - t < 60]
            same_long_count = sum(1 for _, txt in recent_texts if len(norm_msg) >= 15 and txt == norm_msg)
            has_auto_reply_marker = bool(norm_msg and any(marker in norm_msg for marker in BOT_AUTO_REPLY_MARKERS))
            auto_reply_count = sum(
                1 for _, txt in recent_texts if any(marker in txt for marker in BOT_AUTO_REPLY_MARKERS)
            )

            flood_reason = ""
            if len(recent_60s) > 10 or len(timestamps) > 28:
                flood_reason = f"volume excessivo ({len(recent_60s)} em 60s, {len(timestamps)} em 5min)"
            elif same_long_count >= 5:
                flood_reason = f"repetição idêntica ({same_long_count}x em 5min)"
            elif has_auto_reply_marker and auto_reply_count >= 2:
                flood_reason = "resposta automática repetida de outro bot"

            if flood_reason:
                # Evita inundar logs_agente em cada nova mensagem repetida do mesmo flood
                if same_long_count in (5, 10) or len(timestamps) in (29, 40) or auto_reply_count == 2:
                    await supabase_service.registrar_log(
                        "WARN",
                        f"Loop ou flood detectado para {remote_jid} na loja {empresa_id}: {flood_reason}. Ativando transbordo humano para proteger custos de API.",
                        {
                            "session_id": session_id,
                            "reason": flood_reason,
                            "total_5min": len(timestamps),
                            "recent_60s": len(recent_60s),
                            "same_long_count": same_long_count,
                        },
                    )
                    try:
                        await supabase_service.set_transbordo_humano(empresa_id, phone_number, True)
                    except Exception as ex_tb:
                        logger.error(f"Erro ao setar transbordo humano: {ex_tb}")
                return

            # 🛡️ 7. BLINDAGEM DE DESPEDIDAS E PING-PONG DE FECHAMENTO ENTRE BOTS:
            raw_text_for_check = extracted_text.strip().lower()
            
            CLOSING_WORDS = {
                "obrigado", "obrigada", "valeu", "valeu!", "tchau", "tchau!", "flw", "tmj",
                "de nada", "por nada", "encerrar", "encerrando", "até mais", "ate mais"
            }
            recent_interaction = len([t for t in timestamps[:-1] if now_mono - t < 180]) > 0
            if raw_text_for_check in CLOSING_WORDS and recent_interaction:
                history = await agent_service.get_chat_history(session_id, limit=5)
                if history and history[-1].get("role") == "assistant":
                    last_ai = history[-1].get("content", "").lower()
                    if any(w in last_ai for w in ["boa noite", "bom dia", "boa tarde", "disposição", "obrigad", "qualquer coisa", "abraço", "até mais", "encerrar", "disponíveis"]):
                        logger.info(f"Ping-pong de despedida evitado para {remote_jid}: cliente='{raw_text_for_check}'. Silenciando.")
                        await agent_service.save_message_to_history(session_id, "user", raw_text_for_check)
                        return

            await supabase_service.registrar_log("INFO", f"Mensagem recebida para loja {empresa_id} ({empresa_data.get('nome_empresa')}): {push_name} ({remote_jid})", {
                "message_type": message_type,
                "instance": instance,
                "apikey": apikey[:10] if apikey else "N/A",
                "event": event,
                "empresa_id": empresa_id,
                "has_base64": bool(message_obj.get("base64"))
            })

            # 8. VERIFICAÇÃO DE REGRA OBRIGATÓRIA: agente_desabilitado (tabela empresa)
            if empresa_data.get("agente_desabilitado"):
                await supabase_service.registrar_log(
                    "WARN",
                    f"Agente DESABILITADO para a loja {empresa_id} ({empresa_data.get('nome_empresa')}). Ignorando mensagem de {remote_jid}.",
                    {"empresa_id": empresa_id, "remote_jid": remote_jid, "instance": instance},
                )
                return

            # 8.5 MODO SÓ LINK (Redireciona do WhatsApp direto para o ProIA Pedir — 0 tokens, 95% mais leve!)
            if empresa_data.get("modo_so_link"):
                # Regra obrigatória: só envia o link quando a loja estiver marcada como ABERTA
                if empresa_data.get("loja_fechada_manual"):
                    await supabase_service.registrar_log(
                        "INFO",
                        f"[Modo So Link] Loja {empresa_id} fechada — nao enviando link para {phone_number}.",
                        {"empresa_id": empresa_id, "phone_number": phone_number, "instance": instance},
                    )
                    return

                # Cooldown de 6 horas por cliente para não fazer spam se ele mandar várias msgs seguidas
                cd_key = f"{empresa_id}:{phone_number}"
                now_ts = time.time()
                last_sent = SO_LINK_COOLDOWN.get(cd_key, 0.0)
                if now_ts - last_sent < 6 * 3600:
                    return

                SO_LINK_COOLDOWN[cd_key] = now_ts
                if len(SO_LINK_COOLDOWN) > 5000:
                    stale = [k for k, v in SO_LINK_COOLDOWN.items() if now_ts - v > 6 * 3600]
                    for k in stale[:2000]:
                        SO_LINK_COOLDOWN.pop(k, None)

                # Pausa natural anti-ban antes de enviar o link
                await asyncio.sleep(random.uniform(1.5, 2.8))

                # Link sempre limpo (sem ?tel=/?nome=) para evitar colisão de sessões caso encaminhado
                link_pedir = f"https://pedir.proia.com.br/{empresa_id}"

                base_msg = str(empresa_data.get("msg_so_link") or "").strip() or "Use o link abaixo para realizar o seu pedido 👇"
                final_link_msg = f"{base_msg}\n{link_pedir}"

                sent_ok = await evolution_service.send_text_message(instance, remote_jid, final_link_msg)
                await supabase_service.registrar_log(
                    "INFO" if sent_ok else "WARN",
                    f"[Modo So Link] Link enviado para {phone_number} na loja {empresa_id} (ok={sent_ok})",
                    {"empresa_id": empresa_id, "phone_number": phone_number, "instance": instance},
                )
                return

            # 9. Registrar cliente em clientes_whatsapp
            await supabase_service.registrar_cliente_se_nao_existir(empresa_id, phone_number, push_name)

            # 10. VERIFICAÇÃO DE REGRA OBRIGATÓRIA: transbordo_humano
            cliente_db = await supabase_service.get_cliente_whatsapp(empresa_id, phone_number)
            if cliente_db and cliente_db.get("transbordo_humano"):
                pausa_ate_str = cliente_db.get("pausa_ia_ate")
                transbordo_at_str = cliente_db.get("transbordo_at")
                is_expired = False
                now_utc = datetime.now(timezone.utc)

                if pausa_ate_str:
                    try:
                        pausa_ate = datetime.fromisoformat(pausa_ate_str.replace("Z", "+00:00"))
                        if now_utc > pausa_ate:
                            is_expired = True
                    except Exception:
                        pass
                elif transbordo_at_str:
                    try:
                        transbordo_at = datetime.fromisoformat(transbordo_at_str.replace("Z", "+00:00"))
                        if now_utc - transbordo_at > timedelta(hours=1):
                            is_expired = True
                    except Exception:
                        pass

                if is_expired:
                    logger.info(f"Pausa de IA expirada para {phone_number}. Reativando IA automaticamente.")
                    await supabase_service.set_transbordo_humano(empresa_id, phone_number, status=False)
                else:
                    await supabase_service.registrar_log(
                        "WARN",
                        f"Transbordo humano ATIVO para {phone_number} na loja {empresa_id}. Ignorando mensagem.",
                        {
                            "empresa_id": empresa_id,
                            "phone_number": phone_number,
                            "pausa_ia_ate": pausa_ate_str,
                            "transbordo_at": transbordo_at_str,
                        },
                    )
                    return

            # 11. Indicador de presença imediata no WhatsApp
            presence_type = "recording" if message_type == "audioMessage" else "composing"
            await evolution_service.send_presence(instance, remote_jid, presence_type)

            # 12. Extrair conteúdo da mensagem (Texto, Imagem, PDF, Áudio ou Localização GPS)
            user_message_text = ""
            base64_data = message_obj.get("base64")
            if not base64_data:
                base64_data = data.get("base64")

            # Download de mídia sob demanda (WAHA URL ou Evolution Base64)
            if not base64_data and message_type in ["imageMessage", "documentMessage", "audioMessage"]:
                waha_media_url = data.get("_waha_media_url")
                if waha_media_url:
                    base64_data = await evolution_service.download_waha_media_base64(waha_media_url)
                else:
                    base64_data = await evolution_service.get_media_base64(instance, key)

            caption = (
                message_obj.get("imageMessage", {}).get("caption") or
                message_obj.get("documentMessage", {}).get("caption") or
                data.get("caption") or ""
            )

            if message_type in ["imageMessage", "documentMessage"]:
                if base64_data:
                    user_message_text = await vision_service.analyze_image_or_receipt(base64_data, caption, message_type)
                    await supabase_service.registrar_log("INFO", f"Visao analisou: {caption or 'documento'}")
                else:
                    user_message_text = caption or "[Cliente enviou uma imagem/documento]"

            elif message_type == "audioMessage":
                if base64_data:
                    user_message_text = await audio_service.transcribe_audio(base64_data)
                    logger.info(f"Audio transcrito para {remote_jid}: '{user_message_text}'")
                else:
                    user_message_text = ""

                if not user_message_text or not str(user_message_text).strip():
                    await supabase_service.registrar_log(
                        "WARN",
                        f"Falha ao transcrever audio de {remote_jid} na instancia {instance}.",
                        {
                            "instance": instance,
                            "remote_jid": remote_jid,
                            "has_base64": bool(base64_data),
                            "base64_len": len(base64_data) if base64_data else 0,
                            "waha_media_url": data.get("_waha_media_url") or None,
                            "audio_error": getattr(audio_service, "last_error", "")[:400],
                        },
                    )
                    fallback_audio_msg = "Desculpe, não consegui entender o áudio com clareza. 😊 Você poderia digitar ou enviar outro áudio?"
                    await agent_service.save_message_to_history(session_id, "assistant", fallback_audio_msg)
                    await _humanize_reply_delay(instance, remote_jid, fallback_audio_msg, msg_start_monotonic)
                    await _send_text_with_log(instance, remote_jid, fallback_audio_msg, context="fallback_audio")
                    return

            elif message_type in ["locationMessage", "liveLocationMessage"]:
                loc_data = message_obj.get("locationMessage") or message_obj.get("liveLocationMessage") or {}
                lat = loc_data.get("degreesLatitude")
                lng = loc_data.get("degreesLongitude")
                address = loc_data.get("address") or loc_data.get("name") or "Localização enviada via GPS"

                await agent_service.save_message_to_history(
                    session_id,
                    "user",
                    f"[Cliente enviou localização GPS via WhatsApp: Lat {lat}, Lng {lng}, Endereço/Nome: '{address}']"
                )

                written_addr_msg = (
                    "Recebi sua localização pelo WhatsApp! 📍 Mas para garantir que seu pedido chegue certinho "
                    "e calcularmos a taxa de entrega exata, por favor digite seu endereço completo por escrito: "
                    "Nome da Rua, Número da casa e Bairro. 😊"
                )
                await agent_service.save_message_to_history(session_id, "assistant", written_addr_msg)
                await _humanize_reply_delay(instance, remote_jid, written_addr_msg, msg_start_monotonic)
                await _send_text_with_log(instance, remote_jid, written_addr_msg, context="localizacao_gps")
                return

            else:
                user_message_text = _extract_text_from_message_obj(message_obj, caption=caption) or "Mensagem recebida"

            if not user_message_text or not str(user_message_text).strip():
                user_message_text = "Olá!"
            else:
                user_message_text = str(user_message_text).strip()

            # Manter presença ativa durante processamento da IA
            await evolution_service.send_presence(instance, remote_jid, presence_type)

            # 13. Executar o Agente Inteligente com cascata econômica e segura
            chosen_model_initial = settings.TESTER_MODEL_NAME if is_tester else settings.MODEL_NAME
            try:
                reply_text = await agent_service.run_agent(
                    empresa_data=empresa_data,
                    empresa_rows=empresa_rows,
                    contact_name=push_name,
                    remote_jid=remote_jid,
                    user_message=user_message_text,
                    instance=instance,
                    model_override=chosen_model_initial,
                    save_user_message=True
                )
            except Exception as e:
                await supabase_service.registrar_log("WARN", f"Modelo principal ({chosen_model_initial}) falhou. Ativando Sub-Agente ({settings.FALLBACK_MODEL_NAME}): {e}")
                try:
                    reply_text = await agent_service.run_agent(
                        empresa_data=empresa_data,
                        empresa_rows=empresa_rows,
                        contact_name=push_name,
                        remote_jid=remote_jid,
                        user_message=user_message_text,
                        instance=instance,
                        model_override=settings.FALLBACK_MODEL_NAME,
                        save_user_message=False
                    )
                except Exception as ex:
                    await supabase_service.registrar_log("ERROR", f"Sub-Agente ({settings.FALLBACK_MODEL_NAME}) falhou. Ativando emergência ({settings.SECOND_FALLBACK_MODEL_NAME}): {ex}")
                    try:
                        reply_text = await agent_service.run_agent(
                            empresa_data=empresa_data,
                            empresa_rows=empresa_rows,
                            contact_name=push_name,
                            remote_jid=remote_jid,
                            user_message=user_message_text,
                            instance=instance,
                            model_override=settings.SECOND_FALLBACK_MODEL_NAME,
                            save_user_message=False
                        )
                    except Exception as ex2:
                        current_key = (settings.OPENROUTER_API_KEY or settings.OPENAI_API_KEY).strip().strip('"\'')
                        masked_key = f"{current_key[:8]}...{current_key[-4:]}" if len(current_key) >= 12 else ("VAZIA" if not current_key else "CURTA")
                        await supabase_service.registrar_log("ERROR", f"Falha no fallback de emergência ({settings.SECOND_FALLBACK_MODEL_NAME}): {ex2} | KeyInfo: len={len(current_key)}, mask={masked_key}")
                        reply_text = f"Olá! Seja bem-vindo ao {nome_empresa_raw or 'Cantinho do Frango Assado'}! 😊 Um instante, por favor, já estou consultando nosso sistema para te atender."

            # Filtro de segurança: remover links ou markdown de imagem que possam vazar
            clean_text = re.sub(r'!\[.*?\]\([^\)]+\)', '', reply_text)
            clean_text = re.sub(r'https?://\S+\.(?:jpg|jpeg|png|webp)', '', clean_text)
            clean_text = re.sub(r'\n{3,}', '\n\n', clean_text).strip()

            # 14. Aplicar ritmo humano (Human Pacing) e enviar a resposta
            if clean_text:
                await _humanize_reply_delay(instance, remote_jid, clean_text, msg_start_monotonic)
                await _send_text_with_log(instance, remote_jid, clean_text, context="resposta_ia")

                # Se a mensagem recebida foi áudio, sintetizar áudio TTS
                if message_type == "audioMessage":
                    try:
                        audio_b64 = await tts_service.synthesize_speech(clean_text, voz=voz_agente)
                        if audio_b64:
                            sent = await evolution_service.send_whatsapp_audio(instance, remote_jid, audio_b64)
                            if sent:
                                await supabase_service.registrar_log("INFO", "Audio TTS enviado com sucesso no WhatsApp")
                            else:
                                await supabase_service.registrar_log("ERROR", "Falha ao enviar audio via Evolution API")
                        else:
                            await supabase_service.registrar_log("WARN", "TTS retornou None (sem audio gerado)")
                    except Exception as e_tts:
                        await supabase_service.registrar_log("ERROR", f"Falha no fluxo TTS de audio: {e_tts}")

    except Exception as e:
        error_trace = traceback.format_exc()
        logger.error(f"Erro no processamento da mensagem: {e}", exc_info=True)
        try:
            if remote_jid and empresa_id:
                phone_num = remote_jid.split('@')[0] if remote_jid else ""
                await supabase_service.set_transbordo_humano(empresa_id, phone_num, status=True)
                await supabase_service.registrar_log("CRITICAL", f"Excecao severa -> Transbordo humano ativado para {remote_jid}: {e}", {
                    "traceback": error_trace[:800],
                    "instance": instance,
                    "remote_jid": remote_jid
                })
                fallback_msg = "Desculpe, ocorreu uma instabilidade momentânea no atendimento. Um atendente da nossa equipe irá te responder em breve!"
                await _send_text_with_log(instance, remote_jid, fallback_msg, context="fallback_erro_critico")
        except Exception as ex_critical:
            logger.error(f"Falha no handler de erro severo: {ex_critical}")

def _normalize_waha_webhook_to_evolution_envelope(body: Dict[str, Any]) -> Dict[str, Any]:
    """Converte payload de webhook do WAHA (GOWS) para o envelope padrão messages.upsert do processador."""
    session_name = str(body.get("session") or "").strip()
    if session_name:
        evolution_service.register_instance_provider(session_name, "waha")

    payload = body.get("payload") or {}
    raw_data = payload.get("_data") or {}
    info = raw_data.get("Info") or {}

    raw_from = str(payload.get("from") or payload.get("chatId") or "").strip()
    if raw_from.endswith("@c.us"):
        remote_jid = raw_from.replace("@c.us", "@s.whatsapp.net")
    else:
        remote_jid = raw_from

    sender_alt = str(info.get("SenderAlt") or info.get("RecipientAlt") or "").strip()
    if sender_alt.endswith("@c.us"):
        sender_alt = sender_alt.replace("@c.us", "@s.whatsapp.net")

    body_text = str(payload.get("body") or "").strip()
    has_media = bool(payload.get("hasMedia"))
    media_obj = payload.get("media") or {}
    media_url = str(media_obj.get("url") or "").strip()
    mimetype = str(media_obj.get("mimetype") or "").lower()
    waha_type = str(payload.get("type") or "").lower()
    loc_obj = payload.get("location")

    message_type = "conversation"
    message_obj: Dict[str, Any] = {}

    if isinstance(loc_obj, dict) and (loc_obj.get("latitude") is not None or loc_obj.get("longitude") is not None):
        message_type = "locationMessage"
        message_obj = {
            "locationMessage": {
                "degreesLatitude": loc_obj.get("latitude"),
                "degreesLongitude": loc_obj.get("longitude"),
                "address": loc_obj.get("description") or loc_obj.get("name") or "",
            }
        }
    elif has_media:
        if "audio" in mimetype or waha_type in ("ptt", "audio"):
            message_type = "audioMessage"
            message_obj = {"audioMessage": {"mimetype": mimetype}}
        elif "image" in mimetype or waha_type == "image":
            message_type = "imageMessage"
            message_obj = {"imageMessage": {"caption": body_text, "mimetype": mimetype}}
        else:
            message_type = "documentMessage"
            message_obj = {"documentMessage": {"caption": body_text, "mimetype": mimetype}}
    else:
        message_type = "conversation"
        message_obj = {"conversation": body_text}

    push_name = (
        info.get("PushName")
        or payload.get("notifyName")
        or (payload.get("_data") or {}).get("notifyName")
        or "Cliente"
    )
    metadata = body.get("metadata") or {}
    apikey = str(metadata.get("user_id") or "")

    return {
        "event": "messages.upsert",
        "instance": session_name,
        "apikey": apikey,
        "data": {
            "key": {
                "id": str(payload.get("id") or ""),
                "fromMe": bool(payload.get("fromMe")),
                "remoteJid": remote_jid,
                "remoteJidAlt": sender_alt,
            },
            "messageTimestamp": payload.get("timestamp") or time.time(),
            "messageType": message_type,
            "pushName": push_name,
            "message": message_obj,
            "caption": body_text if has_media else "",
            "_waha_media_url": media_url,
            "_provider": "waha",
        },
    }


@app.post("/webhook/whatsapp")
async def whatsapp_webhook(request: Request, background_tasks: BackgroundTasks):
    try:
        body = await request.json()
        raw_event = str(body.get("event") or "").lower().strip()
        event = raw_event.replace("_", ".")

        # 1a. Webhook nativo WAHA (GOWS): event == "message"
        if raw_event == "message" and body.get("session") and isinstance(body.get("payload"), dict):
            normalized = _normalize_waha_webhook_to_evolution_envelope(body)
            asyncio.create_task(process_whatsapp_message(normalized, source="webhook"))
            return JSONResponse(status_code=200, content={"status": "received", "provider": "waha"})

        # 1b. Webhook nativo Evolution API: event == "messages.upsert"
        if event == "messages.upsert":
            asyncio.create_task(process_whatsapp_message(body, source="webhook"))

        # 2. Repassar eventos do Evolution API para o n8n apenas se explicitamente habilitado
        if getattr(settings, "ENABLE_N8N_FORWARD", False) and settings.N8N_FORWARD_WEBHOOK_URL:
            asyncio.create_task(forward_webhook_to_n8n(body))

        return JSONResponse(status_code=200, content={"status": "received"})
    except Exception as e:
        logger.error(f"Erro ao receber webhook: {e}")
        raise HTTPException(status_code=400, detail="Payload invalido")

@app.post("/webhook/status-pedido")
async def status_pedido_webhook(request: Request):
    try:
        body = await request.json()
        record = body.get("record") or body.get("data") or body
        pedido_id = record.get("id")
        status = record.get("status")
        telefone = record.get("telefone_cliente")
        instance = record.get("instancia_whatsapp") or "vendas-72055e41-11"
        nome_cliente = record.get("nome_cliente", "Cliente").split(" - ")[0]

        if not telefone or not status:
            return JSONResponse(status_code=400, content={"erro": "Dados insuficientes"})

        remote_jid = telefone if "@s.whatsapp.net" in telefone else f"{telefone}@s.whatsapp.net"

        STATUS_MENSAGENS = {
            1: f"Olá, {nome_cliente}! 👨‍🍳 Seu Pedido #{pedido_id} foi RECEBIDO pelo restaurante e já está aguardando preparo!",
            2: f"Olá, {nome_cliente}! 👨‍🍳🔥 Seu Pedido #{pedido_id} está EM PREPARO pela nossa equipe de cozinha!",
            3: f"Olá, {nome_cliente}! 🛵💨 Notícia boa! Seu Pedido #{pedido_id} SAIU PARA ENTREGA! Nosso entregador já está a caminho do seu endereço.",
            4: f"Olá, {nome_cliente}! 🎉 Seu Pedido #{pedido_id} foi ENTREGUE com sucesso! Agradecemos a preferência e bom apetite! 😋",
            5: f"Olá, {nome_cliente}. Seu Pedido #{pedido_id} foi CANCELADO. Se tiver qualquer dúvida, estamos à disposição."
        }

        msg = STATUS_MENSAGENS.get(status)
        if msg:
            emp_id_rec = record.get("empresa_id")
            if emp_id_rec and telefone:
                clean_tel = "".join(ch for ch in str(telefone) if ch.isdigit())
                if clean_tel:
                    await supabase_service.save_webchat_message(
                        empresa_id=int(emp_id_rec),
                        telefone=clean_tel,
                        role="system",
                        conteudo=msg,
                        tipo="order_status",
                        payload_json={"pedido_id": pedido_id, "status": status},
                        lida=False,
                    )
            if record.get("origem_canal") != "webchat":
                await evolution_service.send_text_message(instance, remote_jid, msg)

        return JSONResponse(status_code=200, content={"sucesso": True, "status": status})
    except Exception as e:
        logger.error(f"Erro ao processar webhook status-pedido: {e}")
        return JSONResponse(status_code=500, content={"erro": str(e)})


# =============================================================================
# PROIA WEBCHAT — Canal Proprietário em Tempo Real (Zero Dependência WhatsApp)
# =============================================================================
WEBCHAT_RATE_LIMIT: Dict[str, List[float]] = {}


def _normalize_webchat_phone(raw_phone: str) -> str:
    digits = "".join(ch for ch in str(raw_phone or "") if ch.isdigit())
    if len(digits) in (10, 11) and not digits.startswith("55"):
        digits = "55" + digits
    return digits


_WEBCHAT_SECRET_CACHE: Dict[str, Any] = {"val": "", "ts": 0.0}
WEBCHAT_HOURLY_RATE_LIMIT: Dict[str, List[float]] = {}
WEBCHAT_IP_MIN_LIMIT: Dict[str, List[float]] = {}
WEBCHAT_IP_HOUR_LIMIT: Dict[str, List[float]] = {}

async def _get_webchat_internal_secret() -> str:
    now = time.time()
    if _WEBCHAT_SECRET_CACHE["val"] and (now - _WEBCHAT_SECRET_CACHE["ts"]) < 300:
        return str(_WEBCHAT_SECRET_CACHE["val"])
    segredos = await supabase_service.get_segredos(["webchat_internal_secret"])
    val = str(segredos.get("webchat_internal_secret") or "").strip()
    if val:
        _WEBCHAT_SECRET_CACHE["val"] = val
        _WEBCHAT_SECRET_CACHE["ts"] = now
    return val

def _sanitize_untrusted_text(raw: str, max_len: int = 1000) -> str:
    txt = str(raw or "").strip()[:max_len]
    # Remove tentativas de injetar tags internas de contexto do sistema
    txt = re.sub(r"\[CONTEXTO INTERNO[^\]]*\]", "", txt, flags=re.IGNORECASE)
    return txt.strip()

def _check_sliding_limit(store: Dict[str, List[float]], key: str, limit: int, window_sec: int, now_ts: float) -> bool:
    hist = [t for t in store.get(key, []) if now_ts - t < window_sec]
    if len(hist) >= limit:
        store[key] = hist
        return False
    hist.append(now_ts)
    store[key] = hist
    # Limpeza periódica para evitar crescimento infinito de memória
    if len(store) > 5000:
        stale = [k for k, v in store.items() if not v or (now_ts - v[-1]) > window_sec]
        for k in stale[:2000]:
            store.pop(k, None)
    return True


@app.post("/api/webchat/message")
async def webchat_send_message(request: Request):
    """
    Recebe mensagem do cliente no ProIA Chat Web (texto, áudio ou imagem/comprovante PIX),
    processa mídia 100% em memória (zero Storage/Base64 no banco), roda o mesmo Agente IA
    e grava a conversa em public.chat_mensagens (Supabase Realtime).
    Protegido por X-Webchat-Secret, rate limit por IP/telefone e trava anti-fraude.
    """
    try:
        # 0. Autenticação obrigatória da Edge Function (bloqueia chamadas diretas de robôs na VPS)
        expected_secret = await _get_webchat_internal_secret()
        provided_secret = str(request.headers.get("x-webchat-secret") or "").strip()
        if expected_secret and not hmac.compare_digest(provided_secret, expected_secret):
            logger.warning(f"[WebChat Security] Acesso direto bloqueado sem X-Webchat-Secret válido (IP={request.client.host if request.client else '?'})")
            return JSONResponse(status_code=403, content={"sucesso": False, "erro": "Acesso não autorizado."})

        body = await request.json()

        # Honeypot anti-bot
        if str(body.get("website") or body.get("hp_field") or "").strip():
            logger.warning("[WebChat Security] Bot bloqueado via honeypot.")
            return JSONResponse(status_code=200, content={"sucesso": True, "modo": "humano", "reply": None})

        slug = str(body.get("slug") or "").strip().lower()[:80]
        empresa_id_req = body.get("empresa_id")
        raw_phone = str(body.get("telefone") or "").strip()
        nome_cliente = _sanitize_untrusted_text(body.get("nome") or "Cliente", max_len=60) or "Cliente"
        texto_raw = str(body.get("texto") or "").strip()
        audio_b64 = str(body.get("audio_base64") or "").strip()
        imagem_b64 = str(body.get("imagem_base64") or "").strip()

        phone_number = _normalize_webchat_phone(raw_phone)
        if len(phone_number) < 10 or len(phone_number) > 15:
            return JSONResponse(status_code=400, content={"sucesso": False, "erro": "Telefone inválido."})

        if not texto_raw and not audio_b64 and not imagem_b64:
            return JSONResponse(status_code=400, content={"sucesso": False, "erro": "Envie texto, áudio ou imagem."})

        # Limites rígidos de payload (anti-drain de tokens e memória)
        if len(texto_raw) > 1200:
            return JSONResponse(status_code=413, content={"sucesso": False, "erro": "Mensagem muito longa. Resuma em até 1.000 caracteres."})
        if len(audio_b64) > 2_200_000 or len(imagem_b64) > 2_500_000:
            return JSONResponse(status_code=413, content={"sucesso": False, "erro": "Arquivo muito grande. Envie um arquivo menor."})

        texto = _sanitize_untrusted_text(texto_raw, max_len=1000)

        # Rate-limit duplo anti-robô e anti-drain de tokens (IP + Telefone, minuto + hora)
        now_ts = time.time()
        client_ip = str(request.headers.get("x-client-ip") or (request.client.host if request.client else "unknown")).split(",")[0].strip()
        rl_key = f"{slug or empresa_id_req}:{phone_number}"

        if not _check_sliding_limit(WEBCHAT_RATE_LIMIT, rl_key, limit=8, window_sec=60, now_ts=now_ts):
            return JSONResponse(status_code=429, content={"sucesso": False, "erro": "Muitas mensagens seguidas. Aguarde alguns segundos."})
        if not _check_sliding_limit(WEBCHAT_HOURLY_RATE_LIMIT, rl_key, limit=45, window_sec=3600, now_ts=now_ts):
            return JSONResponse(status_code=429, content={"sucesso": False, "erro": "Limite de mensagens por hora atingido. Aguarde um pouco para continuar."})
        if client_ip and client_ip != "unknown":
            if not _check_sliding_limit(WEBCHAT_IP_MIN_LIMIT, client_ip, limit=20, window_sec=60, now_ts=now_ts):
                return JSONResponse(status_code=429, content={"sucesso": False, "erro": "Muitas solicitações vindas desta rede. Aguarde um minuto."})
            if not _check_sliding_limit(WEBCHAT_IP_HOUR_LIMIT, client_ip, limit=120, window_sec=3600, now_ts=now_ts):
                return JSONResponse(status_code=429, content={"sucesso": False, "erro": "Limite temporário de solicitações atingido."})

        empresa_data = await supabase_service.get_empresa_by_slug_or_id(
            slug=slug,
            empresa_id=int(empresa_id_req) if empresa_id_req else None,
        )
        if not empresa_data:
            return JSONResponse(status_code=404, content={"sucesso": False, "erro": "Loja não encontrada."})

        empresa_id = int(empresa_data["id"])
        session_id = f"{empresa_id}_{phone_number}"
        remote_jid = f"{phone_number}@s.whatsapp.net"

        async with get_session_lock(session_id):
            user_message_text = texto
            msg_tipo = "text"
            transcription = None

            # 1. Processa áudio ou imagem 100% em memória e descarta o arquivo bruto imediatamente
            if audio_b64:
                msg_tipo = "audio"
                transcription = await audio_service.transcribe_audio(audio_b64)
                audio_b64 = ""  # Libera memória imediatamente
                if transcription and transcription.strip():
                    user_message_text = transcription.strip()
                else:
                    fallback_audio = "Desculpe, não consegui entender o áudio com clareza. 😊 Pode digitar ou gravar novamente?"
                    await supabase_service.save_webchat_message(empresa_id, phone_number, "user", "[Áudio não compreendido]", tipo="audio")
                    saved_fb = await supabase_service.save_webchat_message(empresa_id, phone_number, "assistant", fallback_audio, tipo="text")
                    await supabase_service.touch_webchat_cliente(empresa_id, phone_number, nome_cliente, fallback_audio, increment_unread=True)
                    return JSONResponse(status_code=200, content={
                        "sucesso": True,
                        "modo": "ia",
                        "reply": fallback_audio,
                        "message": saved_fb,
                    })
            elif imagem_b64:
                msg_tipo = "image"
                clean_img_b64 = imagem_b64.split(",", 1)[1] if "," in imagem_b64 else imagem_b64
                user_message_text = await vision_service.analyze_image_or_receipt(clean_img_b64, texto, "imageMessage")
                imagem_b64 = ""  # Libera memória imediatamente

            # 2. Grava mensagem do cliente em chat_mensagens (somente texto leve!)
            display_user_text = (
                f"🎙️ {user_message_text}" if msg_tipo == "audio"
                else (f"📎 {texto or 'Imagem/Comprovante enviado'}" if msg_tipo == "image" else user_message_text)
            )
            await supabase_service.save_webchat_message(
                empresa_id=empresa_id,
                telefone=phone_number,
                role="user",
                conteudo=display_user_text,
                tipo=msg_tipo,
                payload_json={"transcricao": transcription} if transcription else {},
                lida=False,
            )
            await supabase_service.touch_webchat_cliente(
                empresa_id=empresa_id,
                telefone=phone_number,
                nome=nome_cliente,
                ultima_mensagem=display_user_text,
                increment_unread=True,
            )

            # 3. Portão de Disponibilidade (0 tokens de IA, com cooldown anti-spam)
            nome_loja = str(empresa_data.get("nome_empresa") or "nossa loja").strip()

            async def _send_auto_notice(reason: str, texto_aviso: str, cooldown_min: int, modo: str):
                already_sent = await supabase_service.has_recent_webchat_message(
                    empresa_id=empresa_id,
                    telefone=phone_number,
                    tipo="auto_notice",
                    reason=reason,
                    minutes=cooldown_min,
                )
                if already_sent:
                    return JSONResponse(status_code=200, content={"sucesso": True, "modo": modo, "reply": None})

                saved_notice = await supabase_service.save_webchat_message(
                    empresa_id=empresa_id,
                    telefone=phone_number,
                    role="assistant",
                    conteudo=texto_aviso,
                    tipo="auto_notice",
                    payload_json={"reason": reason},
                    lida=True,
                )
                return JSONResponse(status_code=200, content={
                    "sucesso": True,
                    "modo": modo,
                    "reply": texto_aviso,
                    "message": saved_notice,
                })

            # 3a. Loja fechada manualmente
            if empresa_data.get("loja_fechada_manual"):
                msg_fechada = str(empresa_data.get("msg_loja_fechada") or "").strip()
                if not msg_fechada:
                    msg_fechada = (
                        f"Olá, *{nome_cliente.split()[0]}*! 🔒 No momento o *{nome_loja}* está fechado.\n\n"
                        f"Você pode continuar explorando nosso cardápio e assim que abrirmos será um prazer atender seu pedido!"
                    )
                return await _send_auto_notice("loja_fechada", msg_fechada, cooldown_min=30, modo="fechada")

            # 3b. IA desativada globalmente na loja
            if empresa_data.get("agente_desabilitado"):
                human_active = await supabase_service.has_recent_webchat_message(
                    empresa_id=empresa_id,
                    telefone=phone_number,
                    role="human",
                    minutes=15,
                )
                if human_active:
                    return JSONResponse(status_code=200, content={"sucesso": True, "modo": "humano", "reply": None})

                msg_ia_off = str(empresa_data.get("msg_ia_desativada") or "").strip()
                if not msg_ia_off:
                    msg_ia_off = (
                        f"Recebemos sua mensagem, *{nome_cliente.split()[0]}*! 😊\n"
                        f"No momento nosso atendimento está sendo feito diretamente pela equipe do *{nome_loja}*. "
                        f"Aguarde só um instante que já vamos te responder por aqui!"
                    )
                return await _send_auto_notice("ia_desativada", msg_ia_off, cooldown_min=60, modo="humano")

            # 3c. Transbordo humano individual (IA pausada só para este cliente)
            cliente_db = await supabase_service.get_cliente_whatsapp(empresa_id, phone_number)
            if cliente_db and cliente_db.get("transbordo_humano"):
                pausa_ate_str = cliente_db.get("pausa_ia_ate")
                transbordo_at_str = cliente_db.get("transbordo_at")
                is_expired = False
                now_utc = datetime.now(timezone.utc)
                if pausa_ate_str:
                    try:
                        if now_utc > datetime.fromisoformat(pausa_ate_str.replace("Z", "+00:00")):
                            is_expired = True
                    except Exception:
                        pass
                elif transbordo_at_str:
                    try:
                        if now_utc - datetime.fromisoformat(transbordo_at_str.replace("Z", "+00:00")) > timedelta(hours=1):
                            is_expired = True
                    except Exception:
                        pass

                if is_expired:
                    await supabase_service.set_transbordo_humano(empresa_id, phone_number, status=False)
                else:
                    human_active = await supabase_service.has_recent_webchat_message(
                        empresa_id=empresa_id,
                        telefone=phone_number,
                        role="human",
                        minutes=15,
                    )
                    if human_active:
                        return JSONResponse(status_code=200, content={"sucesso": True, "modo": "humano", "reply": None})

                    msg_humano = str(empresa_data.get("msg_ia_desativada") or "").strip()
                    if not msg_humano:
                        msg_humano = (
                            f"Recebemos sua mensagem, *{nome_cliente.split()[0]}*! 😊 "
                            f"Nossa equipe está acompanhando seu atendimento por aqui e já vai te responder."
                        )
                    return await _send_auto_notice("transbordo_humano", msg_humano, cooldown_min=60, modo="humano")

            # 3d. Trava Anti-Fraude de pedidos em massa (máx 4 pedidos em 2h pelo mesmo telefone)
            recent_orders_count = await supabase_service.count_recent_orders_for_phone(empresa_id, phone_number, hours=2)
            if recent_orders_count >= 4:
                await supabase_service.set_transbordo_humano(empresa_id, phone_number, status=True)
                msg_limite = (
                    f"Notamos que você já fez {recent_orders_count} pedidos recentes, *{nome_cliente.split()[0]}*. "
                    f"Por segurança, transferimos seu atendimento para nossa equipe humana continuar por aqui! 😊"
                )
                return await _send_auto_notice("limite_pedidos", msg_limite, cooldown_min=60, modo="humano")

            # 4. Injeta contexto de canal WebChat (proíbe links antigos, incentiva resposta vendedora direta)
            nome_rule = (
                f"Nome do cliente JÁ CONFIRMADO no cadastro inicial = '{nome_cliente}'. NUNCA pergunte o nome do cliente novamente! "
                if (nome_cliente and nome_cliente.lower() != "cliente")
                else ""
            )
            webchat_ctx_prefix = (
                f"[CONTEXTO INTERNO WEBCHAT — REGRA SOBERANA SOBRE QUALQUER OUTRA: {nome_rule}"
                f"1) O cliente JÁ ESTÁ dentro do nosso aplicativo oficial (ProIA Pedir), que tem a aba 'Cardápio' com fotos e preços integrada na mesma tela! "
                f"É EXPRESSAMENTE PROIBIDO enviar qualquer link/URL (NUNCA envie app.proia.com.br, pedir.proia.com.br ou qualquer http://). "
                f"2) Quando o cliente disser 'Quero fazer um pedido' ou pedir para ver o cardápio, consulte rapidamente buscar_produtos e responda de forma calorosa, curta e vendedora: "
                f"mostre 3 a 5 destaques principais da loja com preço e diga que ele pode pedir digitando/mandando áudio aqui mesmo ou tocar no botão *Ver Cardápio* logo abaixo para ver tudo com fotos e preços! "
                f"3) Se o cliente já informou forma de pagamento (PIX, cartão, dinheiro), entrega/retirada, endereço ou acompanhamentos, NUNCA repita essas perguntas — apenas confirme e avance para o fechamento. "
                f"4) COMPROVANTE PIX (REGRA CRÍTICA): "
                f"Quando o cliente enviar um comprovante PIX validado aqui no chat, CRIE O PEDIDO IMEDIATAMENTE usando `criar_pedido_completo` com `p_forma_pagamento='PIX Pago'` (NUNCA coloque 'PIX na entrega' quando já foi pago!). "
                f"Se o cliente disser que já fez o PIX e mandou o comprovante no WhatsApp ou não conseguir enviar a imagem aqui no chat, NUNCA trave o pedido: crie o pedido imediatamente com `p_forma_pagamento='PIX (conferir comprovante)'` e coloque nas observações 'Cliente informou PIX pago / comprovante enviado no WhatsApp — conferir antes de despachar', avisando com gentileza que o pedido já foi enviado para a cozinha e a loja vai conferir o PIX!]\n"
            )
            agent_input_text = f"{webchat_ctx_prefix}{user_message_text}"

            # Executa o mesmo Agente Inteligente com cascata de modelos
            try:
                reply_text = await agent_service.run_agent(
                    empresa_data=empresa_data,
                    empresa_rows=empresa_data,
                    contact_name=nome_cliente,
                    remote_jid=remote_jid,
                    user_message=agent_input_text,
                    instance="webchat",
                    model_override=settings.MODEL_NAME,
                    save_user_message=True,
                )
            except Exception as e1:
                logger.warning(f"[WebChat] Modelo principal falhou ({e1}), usando fallback...")
                try:
                    reply_text = await agent_service.run_agent(
                        empresa_data=empresa_data,
                        empresa_rows=empresa_data,
                        contact_name=nome_cliente,
                        remote_jid=remote_jid,
                        user_message=agent_input_text,
                        instance="webchat",
                        model_override=settings.FALLBACK_MODEL_NAME,
                        save_user_message=False,
                    )
                except Exception as e2:
                    logger.error(f"[WebChat] Fallback falhou ({e2}), usando emergência...")
                    reply_text = await agent_service.run_agent(
                        empresa_data=empresa_data,
                        empresa_rows=empresa_data,
                        contact_name=nome_cliente,
                        remote_jid=remote_jid,
                        user_message=agent_input_text,
                        instance="webchat",
                        model_override=settings.SECOND_FALLBACK_MODEL_NAME,
                        save_user_message=False,
                    )

            clean_text = re.sub(r'!\[.*?\]\([^\)]+\)', '', reply_text or '')
            clean_text = re.sub(r'https?://\S+\.(?:jpg|jpeg|png|webp)', '', clean_text)
            # Blindagem definitiva: jamais vazar link do cardápio antigo (app.proia.com.br) ou do próprio pedir dentro do WebChat
            clean_text = re.sub(r'👉?\s*https?://(?:app|pedir)\.proia\.com\.br\S*', '', clean_text, flags=re.IGNORECASE)
            clean_text = re.sub(r'\n{3,}', '\n\n', clean_text).strip()

            # 5. Enriquece balão com PIX Copia-e-Cola, Cupom Fiscal (NFC-e) e botão interativo "Ver Cardápio"
            extra_payload: Dict[str, Any] = {}
            cupom_match = re.search(r'\[CUPOM_FISCAL:([^|\]]+)(?:\|([^|\]]*))?(?:\|([^\]]*))?\]', clean_text)
            if cupom_match:
                extra_payload["cupom_fiscal"] = {
                    "danfe_url": (cupom_match.group(1) or "").strip(),
                    "numero": (cupom_match.group(2) or "").strip(),
                    "ambiente": (cupom_match.group(3) or "").strip(),
                }
                clean_text = clean_text.replace(cupom_match.group(0), "").strip()

            chave_pix = str(empresa_data.get("chave_pix") or "").strip()
            if chave_pix and "pix" in clean_text.lower():
                extra_payload["pix_key"] = chave_pix
                if any(k in clean_text.lower() for k in ("chave", "comprovante", "pague", "pagar agora")):
                    extra_payload["show_receipt_btn"] = True

            _menu_user_re = re.compile(
                r"\b(card[aá]pio|menu|cat[aá]logo|op[cç][oõ]es|produtos?|tabela|pre[cç]os?|o\s+que\s+(voc[eê]s?\s+)?t[eê]m)\b",
                re.IGNORECASE,
            )
            if _menu_user_re.search(user_message_text or "") or re.search(r"\bcard[aá]pio\b", clean_text, re.IGNORECASE):
                extra_payload["show_menu_btn"] = True

            # 6. Se cliente enviou ÁUDIO, gera resposta TTS em memória (0 bytes no banco/Storage!)
            reply_audio_base64 = None
            if msg_tipo == "audio" and clean_text:
                try:
                    voz_agente = empresa_data.get("voz_agente", "feminina")
                    reply_audio_base64 = await tts_service.synthesize_speech(clean_text, voz=voz_agente)
                except Exception as e_tts:
                    logger.warning(f"[WebChat] Falha ao sintetizar TTS: {e_tts}")

            saved_reply = None
            if clean_text:
                saved_reply = await supabase_service.save_webchat_message(
                    empresa_id=empresa_id,
                    telefone=phone_number,
                    role="assistant",
                    conteudo=clean_text,
                    tipo="text",
                    payload_json=extra_payload,
                    lida=True,
                )
                await supabase_service.touch_webchat_cliente(
                    empresa_id=empresa_id,
                    telefone=phone_number,
                    nome=nome_cliente,
                    ultima_mensagem=clean_text,
                    increment_unread=False,
                )

            return JSONResponse(status_code=200, content={
                "sucesso": True,
                "modo": "ia",
                "reply": clean_text,
                "reply_audio_base64": reply_audio_base64,
                "transcription": transcription,
                "message": saved_reply,
                "payload_json": extra_payload,
            })

    except Exception as e:
        logger.error(f"[WebChat] Erro em /api/webchat/message: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"sucesso": False, "erro": "Erro momentâneo ao processar sua mensagem. Tente novamente."})

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
