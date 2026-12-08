import asyncio
import base64
import logging
import random
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
import httpx
from config import settings

logger = logging.getLogger("evolution_service")

SAFE_WEBHOOK_EVENTS = [
    "CONNECTION_UPDATE",
    "MESSAGES_UPSERT",
    "QRCODE_UPDATED",
]

SAFE_INSTANCE_SETTINGS = {
    "rejectCall": False,
    "msgCall": "",
    "groupsIgnore": True,
    "alwaysOnline": False,
    "readMessages": False,
    "readStatus": False,
    "syncFullHistory": False,
}


class EvolutionService:
    def __init__(self):
        self.base_url = settings.EVOLUTION_API_URL.rstrip("/")
        self.api_key = settings.EVOLUTION_API_KEY
        self.global_api_key: Optional[str] = None
        self.waha_base_url: str = ""
        self.waha_api_key: str = ""
        self.webhook_url = "http://tljykctcs216vr0dfr111zg7.72.61.54.174.sslip.io/webhook/whatsapp"
        self._instance_tokens: Dict[str, str] = {}
        self._instance_providers: Dict[str, str] = {}
        self._last_auto_restart: Dict[str, float] = {}

    def register_instance_token(self, instance: str, token: Optional[str]) -> None:
        if instance and token and str(token).strip():
            self._instance_tokens[instance.strip()] = str(token).strip()

    def register_instance_provider(self, instance: str, provider: Optional[str]) -> None:
        if instance and provider:
            norm = str(provider).strip().lower()
            if norm in ("evolution", "waha"):
                self._instance_providers[instance.strip()] = norm

    def get_instance_provider(self, instance: str) -> str:
        return self._instance_providers.get((instance or "").strip(), "evolution")

    def is_waha(self, instance: str) -> bool:
        return self.get_instance_provider(instance) == "waha" and bool(self.waha_base_url)

    def refresh_runtime_config(
        self,
        api_url: Optional[str] = None,
        api_key: Optional[str] = None,
        webhook_url: Optional[str] = None,
        waha_api_url: Optional[str] = None,
        waha_api_key: Optional[str] = None,
    ) -> None:
        """Atualiza credenciais globais Evolution e WAHA em runtime (ex.: via sa_segredos)."""
        if api_url and api_url.strip():
            self.base_url = api_url.strip().rstrip("/")
        if api_key and api_key.strip():
            self.api_key = api_key.strip()
            self.global_api_key = api_key.strip()
        if webhook_url and webhook_url.strip():
            self.webhook_url = webhook_url.strip()
        if waha_api_url is not None and waha_api_url.strip():
            self.waha_base_url = waha_api_url.strip().rstrip("/")
        if waha_api_key is not None and waha_api_key.strip():
            self.waha_api_key = waha_api_key.strip()

    def get_headers(self, instance: Optional[str] = None) -> dict:
        key = self.global_api_key or (self._instance_tokens.get(instance or "") if instance else None) or self.api_key
        return {
            "apikey": key,
            "Content-Type": "application/json",
        }

    def get_waha_headers(self) -> dict:
        hdrs = {"Content-Type": "application/json"}
        if self.waha_api_key:
            hdrs["X-Api-Key"] = self.waha_api_key
        return hdrs

    @staticmethod
    def _format_number(remote_jid: str) -> str:
        """Preserva JID @lid intacto quando não houver telefone real; para @s.whatsapp.net extrai apenas o número."""
        if not remote_jid:
            return ""
        if "@lid" in remote_jid:
            return remote_jid
        return remote_jid.split("@")[0]

    @staticmethod
    def _format_waha_chat_id(remote_jid: str) -> str:
        """Converte JID interno (@s.whatsapp.net / dígitos / @lid) para o formato chatId do WAHA (@c.us / @lid)."""
        if not remote_jid:
            return ""
        jid = str(remote_jid).strip()
        if jid.endswith("@lid") or jid.endswith("@c.us") or jid.endswith("@g.us"):
            return jid
        if jid.endswith("@s.whatsapp.net"):
            return jid.replace("@s.whatsapp.net", "@c.us")
        digits = "".join(ch for ch in jid if ch.isdigit())
        return f"{digits}@c.us" if digits else jid

    async def download_waha_media_base64(self, media_url: str) -> Optional[str]:
        """Baixa mídia do WAHA (áudio, imagem, PDF) sob demanda e retorna em Base64."""
        if not media_url:
            return None
        raw_url = str(media_url).strip()
        candidates = []
        if self.waha_base_url:
            try:
                parsed = urlparse(raw_url)
                if parsed.path:
                    rebuilt = f"{self.waha_base_url}{parsed.path}" + (f"?{parsed.query}" if parsed.query else "")
                    candidates.append(rebuilt)
            except Exception:
                pass
        if raw_url not in candidates:
            candidates.append(raw_url)

        hdrs = {"X-Api-Key": self.waha_api_key} if self.waha_api_key else {}
        async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as client:
            for target_url in candidates:
                for attempt in range(1, 3):
                    try:
                        res = await client.get(target_url, headers=hdrs)
                        if res.status_code < 400 and res.content:
                            return base64.b64encode(res.content).decode("utf-8")
                        logger.warning(f"WAHA media download HTTP {res.status_code} (tentativa {attempt}/2): {target_url[:140]}")
                    except Exception as e:
                        logger.warning(f"Erro ao baixar midia WAHA ({target_url[:100]}, tentativa {attempt}/2): {e}")
                    if attempt == 1:
                        await asyncio.sleep(0.8)
        return None

    async def resolve_waha_lid(self, instance: str, lid_jid: str) -> Optional[str]:
        """Tenta resolver um @lid para telefone real (@s.whatsapp.net) via endpoint de LIDs do WAHA."""
        if not self.is_waha(instance) or not lid_jid or "@lid" not in lid_jid:
            return None
        lid_clean = lid_jid.split("@")[0]
        url = f"{self.waha_base_url}/api/{instance}/lids/{lid_clean}"
        async with httpx.AsyncClient(timeout=6.0) as client:
            try:
                res = await client.get(url, headers=self.get_waha_headers())
                if res.status_code < 400:
                    data = res.json()
                    pn = (data.get("pn") or data.get("phoneNumber") or "") if isinstance(data, dict) else ""
                    digits = "".join(ch for ch in str(pn).split("@")[0] if ch.isdigit())
                    if len(digits) >= 8:
                        return f"{digits}@s.whatsapp.net"
            except Exception as e:
                logger.debug(f"WAHA resolve_waha_lid ignorado ({lid_jid}): {e}")
        return None

    async def get_connection_state(self, instance: str) -> Optional[str]:
        """Retorna o estado reportado pelo provedor ('open', 'connecting', 'close') ou None em erro."""
        if self.is_waha(instance):
            url = f"{self.waha_base_url}/api/sessions/{instance}"
            async with httpx.AsyncClient(timeout=8.0) as client:
                try:
                    res = await client.get(url, headers=self.get_waha_headers())
                    if res.status_code < 400:
                        st = str((res.json() or {}).get("status") or "").upper()
                        if st == "WORKING":
                            return "open"
                        if st in ("SCAN_QR_CODE", "STARTING"):
                            return "connecting"
                        return "close"
                except Exception as e:
                    logger.warning(f"Erro ao consultar status WAHA de {instance}: {e}")
            return None

        url = f"{self.base_url}/instance/connectionState/{instance}"
        async with httpx.AsyncClient(timeout=8.0) as client:
            try:
                res = await client.get(url, headers=self.get_headers(instance))
                if res.status_code < 400:
                    data = res.json()
                    return (
                        (data.get("instance") or {}).get("state")
                        or data.get("state")
                        or None
                    )
            except Exception as e:
                logger.warning(f"Erro ao consultar connectionState de {instance}: {e}")
        return None

    async def probe_live_socket(self, instance: str, owner_phone: str) -> bool:
        """
        Executa uma consulta IQ real no WhatsApp para confirmar se o socket
        está realmente vivo e não em estado 'zumbi'.
        """
        digits = "".join(ch for ch in str(owner_phone or "") if ch.isdigit())
        if len(digits) < 8:
            digits = "5577981070660"

        if self.is_waha(instance):
            url = f"{self.waha_base_url}/api/contacts/check-exists"
            async with httpx.AsyncClient(timeout=10.0) as client:
                try:
                    res = await client.get(
                        url,
                        headers=self.get_waha_headers(),
                        params={"phone": digits, "session": instance},
                    )
                    if res.status_code < 400:
                        data = res.json()
                        return isinstance(data, dict) and ("numberExists" in data or "chatId" in data)
                except Exception as e:
                    logger.warning(f"Socket probe WAHA falhou em {instance}: {e}")
            return False

        url = f"{self.base_url}/chat/whatsappNumbers/{instance}"
        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                res = await client.post(
                    url,
                    headers=self.get_headers(instance),
                    json={"numbers": [digits]},
                )
                if res.status_code < 400:
                    data = res.json()
                    return isinstance(data, list) and len(data) > 0
            except Exception as e:
                logger.warning(f"Socket probe falhou em {instance}: {e}")
        return False

    async def find_recent_messages(self, instance: str, limit: int = 12) -> List[Dict[str, Any]]:
        """Busca as mensagens mais recentes armazenadas na Evolution API para resgate Pull."""
        url = f"{self.base_url}/chat/findMessages/{instance}"
        payload = {"where": {}, "page": 1, "offset": limit}
        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                res = await client.post(url, headers=self.get_headers(instance), json=payload)
                if res.status_code < 400:
                    data = res.json()
                    records = (
                        (data.get("messages") or {}).get("records")
                        if isinstance(data, dict)
                        else None
                    )
                    if isinstance(records, list):
                        return records
            except Exception as e:
                logger.warning(f"Erro ao consultar findMessages de {instance}: {e}")
        return []

    async def get_webhook_config(self, instance: str) -> Optional[Dict[str, Any]]:
        """Retorna a configuração atual do webhook na Evolution API."""
        url = f"{self.base_url}/webhook/find/{instance}"
        async with httpx.AsyncClient(timeout=8.0) as client:
            try:
                res = await client.get(url, headers=self.get_headers(instance))
                if res.status_code < 400:
                    data = res.json()
                    if isinstance(data, dict):
                        return data
            except Exception as e:
                logger.warning(f"Erro ao consultar webhook/find de {instance}: {e}")
        return None

    async def enforce_safe_webhook_and_settings(
        self,
        instance: str,
        webhook_url: Optional[str] = None,
        webhook_base64: bool = False,
    ) -> bool:
        """
        Reaplica blindagem anti-travamento na Evolution API:
        - groupsIgnore=true, syncFullHistory=false (evita travar por grupos/histórico)
        - webhookBase64=false (evita payloads gigantes travando a fila de webhooks; mídia é baixada sob demanda)
        - apenas 3 eventos essenciais (CONNECTION_UPDATE, MESSAGES_UPSERT, QRCODE_UPDATED)
        """
        target_url = (webhook_url or self.webhook_url).strip()
        async with httpx.AsyncClient(timeout=12.0) as client:
            ok_settings = False
            ok_webhook = False
            try:
                r1 = await client.post(
                    f"{self.base_url}/settings/set/{instance}",
                    headers=self.get_headers(instance),
                    json=SAFE_INSTANCE_SETTINGS,
                )
                ok_settings = r1.status_code < 400
            except Exception as e:
                logger.warning(f"Falha ao aplicar settings/set em {instance}: {e}")

            try:
                r2 = await client.post(
                    f"{self.base_url}/webhook/set/{instance}",
                    headers=self.get_headers(instance),
                    json={
                        "webhook": {
                            "enabled": True,
                            "url": target_url,
                            "webhookByEvents": False,
                            "webhookBase64": bool(webhook_base64),
                            "events": SAFE_WEBHOOK_EVENTS,
                        }
                    },
                )
                ok_webhook = r2.status_code < 400
            except Exception as e:
                logger.warning(f"Falha ao aplicar webhook/set em {instance}: {e}")

            return ok_settings and ok_webhook

    async def restart_instance(self, instance: str) -> bool:
        """
        Reinicia suavemente a sessão SEM deslogar o WhatsApp
        (preserva a autenticação, zero necessidade de ler QR Code novamente).
        """
        if self.is_waha(instance):
            url = f"{self.waha_base_url}/api/sessions/{instance}/restart"
            async with httpx.AsyncClient(timeout=20.0) as client:
                try:
                    res = await client.post(url, headers=self.get_waha_headers())
                    if res.status_code < 400:
                        self._last_auto_restart[instance] = time.time()
                        logger.info(f"Soft-restart WAHA executado com sucesso em {instance} (HTTP {res.status_code})")
                        return True
                    logger.error(f"Falha no soft-restart WAHA de {instance}: HTTP {res.status_code} - {res.text[:200]}")
                except Exception as e:
                    logger.error(f"Excecao no soft-restart WAHA de {instance}: {e}")
            return False

        url = f"{self.base_url}/instance/restart/{instance}"
        async with httpx.AsyncClient(timeout=15.0) as client:
            try:
                res = await client.post(url, headers=self.get_headers(instance))
                if res.status_code in (404, 405):
                    res = await client.put(url, headers=self.get_headers(instance))
                if res.status_code < 400:
                    self._last_auto_restart[instance] = time.time()
                    logger.info(f"Soft-restart executado com sucesso em {instance} (HTTP {res.status_code})")
                    return True
                logger.error(f"Falha no soft-restart de {instance}: HTTP {res.status_code} - {res.text[:200]}")
            except Exception as e:
                logger.error(f"Excecao no soft-restart de {instance}: {e}")
        return False

    async def get_media_base64(self, instance: str, message_key: Dict[str, Any]) -> Optional[str]:
        """
        Baixa o Base64 de mídia (áudio, imagem, PDF) SOB DEMANDA na Evolution API.
        Permite operar com webhookBase64=false sem perder visão computacional nem transcrição de áudio.
        """
        msg_id = (message_key or {}).get("id")
        if not msg_id:
            return None
        url = f"{self.base_url}/chat/getBase64FromMediaMessage/{instance}"
        payload = {
            "message": {"key": {"id": msg_id}},
            "convertToMp4": False,
        }
        async with httpx.AsyncClient(timeout=20.0) as client:
            for attempt in range(1, 3):
                try:
                    res = await client.post(url, headers=self.get_headers(instance), json=payload)
                    if res.status_code < 400:
                        data = res.json()
                        b64 = data.get("base64") if isinstance(data, dict) else None
                        if b64 and str(b64).strip():
                            return str(b64).strip()
                    else:
                        logger.warning(
                            f"getBase64FromMediaMessage HTTP {res.status_code} (tentativa {attempt}/2, {instance}, id={msg_id})"
                        )
                except Exception as e:
                    logger.warning(f"Erro em getBase64FromMediaMessage (tentativa {attempt}/2, {instance}): {e}")
                if attempt == 1:
                    await asyncio.sleep(1.0)
        return None

    async def send_presence(self, instance: str, remote_jid: str, state: str = "composing") -> bool:
        """Envia indicador de 'digitando...' (composing) ou 'gravando áudio...' (recording) no WhatsApp"""
        if self.is_waha(instance):
            chat_id = self._format_waha_chat_id(remote_jid)
            url = f"{self.waha_base_url}/api/startTyping"
            async with httpx.AsyncClient(timeout=5.0) as client:
                try:
                    res = await client.post(
                        url,
                        headers=self.get_waha_headers(),
                        json={"session": instance, "chatId": chat_id},
                    )
                    return res.status_code < 300
                except Exception as e:
                    logger.warning(f"Falha ao enviar presenca WAHA: {e}")
                    return False

        url = f"{self.base_url}/chat/sendPresence/{instance}"
        number = self._format_number(remote_jid)
        payload = {
            "number": number,
            "remoteJid": remote_jid,
            "presence": state,
            "delay": 2000,
        }
        async with httpx.AsyncClient(timeout=5.0) as client:
            try:
                res = await client.post(url, headers=self.get_headers(instance), json=payload)
                return res.status_code < 300
            except Exception as e:
                logger.warning(f"Falha ao enviar presenca Evolution: {e}")
                return False

    async def send_text_message(self, instance: str, remote_jid: str, text: str) -> bool:
        """
        Envia mensagem de texto via WAHA ou Evolution API com retry automático e auto-cura
        caso falhe por erro de rede/5xx.
        """
        if self.is_waha(instance):
            chat_id = self._format_waha_chat_id(remote_jid)
            url = f"{self.waha_base_url}/api/sendText"
            payload = {"session": instance, "chatId": chat_id, "text": text}
            async with httpx.AsyncClient(timeout=18.0) as client:
                for attempt in range(1, 3):
                    try:
                        res = await client.post(url, headers=self.get_waha_headers(), json=payload)
                        if res.status_code < 400:
                            try:
                                await client.post(
                                    f"{self.waha_base_url}/api/stopTyping",
                                    headers=self.get_waha_headers(),
                                    json={"session": instance, "chatId": chat_id},
                                )
                            except Exception:
                                pass
                            return True
                        logger.error(
                            f"WAHA sendText HTTP {res.status_code} (tentativa {attempt}/2, {instance} -> {chat_id}): {res.text[:300]}"
                        )
                        if res.status_code < 500 and res.status_code not in (408, 429):
                            return False
                    except Exception as e:
                        logger.error(f"Erro ao enviar texto WAHA (tentativa {attempt}/2, {instance} -> {chat_id}): {e}")
                    if attempt == 1:
                        await asyncio.sleep(1.5)
            return False

        url = f"{self.base_url}/message/sendText/{instance}"
        payload = {
            "number": self._format_number(remote_jid),
            "text": text,
            "options": {
                "delay": random.randint(900, 1800),
                "presence": "composing",
                "linkPreview": True,
            },
        }
        max_attempts = 2
        transient_failure = False

        async with httpx.AsyncClient(timeout=18.0) as client:
            for attempt in range(1, max_attempts + 1):
                try:
                    res = await client.post(url, headers=self.get_headers(instance), json=payload)
                    if res.status_code < 400:
                        return True
                    logger.error(
                        f"Evolution sendText HTTP {res.status_code} (tentativa {attempt}/{max_attempts}, {instance} -> {remote_jid}): {res.text[:300]}"
                    )
                    if res.status_code < 500 and res.status_code not in (408, 429):
                        return False
                    transient_failure = True
                except Exception as e:
                    transient_failure = True
                    logger.error(
                        f"Erro ao enviar mensagem de texto Evolution API (tentativa {attempt}/{max_attempts}, {instance} -> {remote_jid}): {e}"
                    )
                if attempt < max_attempts:
                    await asyncio.sleep(1.5)

            # Auto-cura emergencial: se falhou 2x por erro 5xx/rede e cooldown de 10min já passou, faz soft-restart e tenta 1x
            if transient_failure:
                now_ts = time.time()
                last_rst = self._last_auto_restart.get(instance, 0.0)
                if now_ts - last_rst > 600:
                    logger.warning(f"Auto-cura em send_text_message: reiniciando socket de {instance} e tentando reenvio...")
                    restarted = await self.restart_instance(instance)
                    if restarted:
                        await asyncio.sleep(3.0)
                        try:
                            res_final = await client.post(url, headers=self.get_headers(instance), json=payload)
                            if res_final.status_code < 400:
                                return True
                        except Exception as e_final:
                            logger.error(f"Falha no reenvio pos-restart em {instance}: {e_final}")

        return False

    async def send_image_message(self, instance: str, remote_jid: str, image_url: str, caption: str = "") -> bool:
        """Envia foto/imagem nativa do produto no WhatsApp via WAHA ou Evolution API"""
        if self.is_waha(instance):
            chat_id = self._format_waha_chat_id(remote_jid)
            url = f"{self.waha_base_url}/api/sendImage"
            payload = {
                "session": instance,
                "chatId": chat_id,
                "file": {
                    "mimetype": "image/jpeg",
                    "url": image_url,
                    "filename": "produto.jpg",
                },
                "caption": caption,
            }
            async with httpx.AsyncClient(timeout=20.0) as client:
                try:
                    res = await client.post(url, headers=self.get_waha_headers(), json=payload)
                    if res.status_code < 300:
                        logger.info(f"Foto enviada com sucesso via WAHA sendImage para {chat_id}")
                        return True
                    logger.warning(f"WAHA sendImage status {res.status_code}: {res.text[:200]}")
                    return False
                except Exception as e:
                    logger.error(f"Erro ao enviar foto WAHA: {e}")
                    return False

        url = f"{self.base_url}/message/sendMedia/{instance}"
        number = self._format_number(remote_jid)
        payload = {
            "number": number,
            "media": image_url,
            "mediaType": "image",
            "mediatype": "image",
            "mimetype": "image/jpeg",
            "caption": caption,
        }
        async with httpx.AsyncClient(timeout=20.0) as client:
            try:
                res = await client.post(url, headers=self.get_headers(instance), json=payload)
                if res.status_code < 300:
                    logger.info(f"Foto enviada com sucesso via sendMedia para {remote_jid}")
                    return True
                logger.warning(f"sendMedia retornou status {res.status_code}: {res.text[:200]}")
                return False
            except Exception as e:
                logger.error(f"Erro ao enviar foto nativa Evolution API: {e}")
                return False

    async def send_whatsapp_audio(self, instance: str, remote_jid: str, base64_audio: str) -> bool:
        """Envia arquivo de áudio PTT/WhatsApp via WAHA ou Evolution API"""
        clean_b64 = base64_audio.split(",")[-1] if "," in base64_audio else base64_audio

        if self.is_waha(instance):
            chat_id = self._format_waha_chat_id(remote_jid)
            mime = "audio/ogg; codecs=opus"
            filename = "audio.ogg"
            if "wav" in base64_audio[:40].lower():
                mime = "audio/wav"
                filename = "audio.wav"
            elif "mp3" in base64_audio[:40].lower() or "mpeg" in base64_audio[:40].lower():
                mime = "audio/mpeg"
                filename = "audio.mp3"

            async with httpx.AsyncClient(timeout=25.0) as client:
                try:
                    res = await client.post(
                        f"{self.waha_base_url}/api/sendVoice",
                        headers=self.get_waha_headers(),
                        json={
                            "session": instance,
                            "chatId": chat_id,
                            "convert": True,
                            "file": {"mimetype": mime, "data": clean_b64, "filename": filename},
                        },
                    )
                    if res.status_code < 300:
                        logger.info(f"Audio PTT enviado com sucesso via WAHA para {chat_id}")
                        return True
                    logger.warning(f"WAHA sendVoice status {res.status_code}: {res.text[:200]}")
                except Exception as e:
                    logger.warning(f"Erro no WAHA sendVoice: {e}")

                try:
                    res_f = await client.post(
                        f"{self.waha_base_url}/api/sendFile",
                        headers=self.get_waha_headers(),
                        json={
                            "session": instance,
                            "chatId": chat_id,
                            "file": {"mimetype": mime, "data": clean_b64, "filename": filename},
                        },
                    )
                    return res_f.status_code < 300
                except Exception as ex:
                    logger.error(f"Erro no fallback WAHA sendFile: {ex}")
                    return False

        url = f"{self.base_url}/message/sendWhatsAppAudio/{instance}"
        number = self._format_number(remote_jid)

        payload = {
            "number": number,
            "audio": clean_b64,
            "options": {
                "delay": 1000,
                "presence": "recording",
                "encoding": True,
            },
        }
        async with httpx.AsyncClient(timeout=25.0) as client:
            try:
                res = await client.post(url, headers=self.get_headers(instance), json=payload)
                if res.status_code < 300:
                    logger.info(f"Audio WhatsApp PTT enviado com sucesso para {remote_jid}")
                    return True
                logger.warning(f"sendWhatsAppAudio (clean base64) status {res.status_code}: {res.text[:200]}")
            except Exception as e:
                logger.warning(f"Erro no sendWhatsAppAudio clean base64: {e}")

            try:
                payload["audio"] = base64_audio if "data:audio" in base64_audio else f"data:audio/wav;base64,{clean_b64}"
                res = await client.post(url, headers=self.get_headers(instance), json=payload)
                if res.status_code < 300:
                    logger.info(f"Audio WhatsApp PTT enviado com sucesso (Data URI) para {remote_jid}")
                    return True
            except Exception as e:
                logger.warning(f"Erro no sendWhatsAppAudio Data URI: {e}")

            try:
                url_media = f"{self.base_url}/message/sendMedia/{instance}"
                mime = "audio/wav" if "wav" in base64_audio.lower() else "audio/mp3"
                payload_media = {
                    "number": number,
                    "media": clean_b64,
                    "mediaType": "audio",
                    "mimetype": mime,
                }
                res_m = await client.post(url_media, headers=self.get_headers(instance), json=payload_media)
                return res_m.status_code < 300
            except Exception as ex:
                logger.error(f"Erro no fallback sendMedia: {ex}")
                return False


evolution_service = EvolutionService()
