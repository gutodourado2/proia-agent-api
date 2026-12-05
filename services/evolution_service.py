import asyncio
import logging
import time
from typing import Any, Dict, List, Optional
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
        self.webhook_url = "http://tljykctcs216vr0dfr111zg7.72.61.54.174.sslip.io/webhook/whatsapp"
        self._instance_tokens: Dict[str, str] = {}
        self._last_auto_restart: Dict[str, float] = {}

    def register_instance_token(self, instance: str, token: Optional[str]) -> None:
        if instance and token and str(token).strip():
            self._instance_tokens[instance.strip()] = str(token).strip()

    def refresh_runtime_config(
        self,
        api_url: Optional[str] = None,
        api_key: Optional[str] = None,
        webhook_url: Optional[str] = None,
    ) -> None:
        """Atualiza credenciais globais da Evolution API em runtime (ex.: via sa_segredos)."""
        if api_url and api_url.strip():
            self.base_url = api_url.strip().rstrip("/")
        if api_key and api_key.strip():
            self.api_key = api_key.strip()
            self.global_api_key = api_key.strip()
        if webhook_url and webhook_url.strip():
            self.webhook_url = webhook_url.strip()

    def get_headers(self, instance: Optional[str] = None) -> dict:
        key = self.global_api_key or (self._instance_tokens.get(instance or "") if instance else None) or self.api_key
        return {
            "apikey": key,
            "Content-Type": "application/json",
        }

    @staticmethod
    def _format_number(remote_jid: str) -> str:
        """Preserva JID @lid intacto quando não houver telefone real; para @s.whatsapp.net extrai apenas o número."""
        if not remote_jid:
            return ""
        if "@lid" in remote_jid:
            return remote_jid
        return remote_jid.split("@")[0]

    async def get_connection_state(self, instance: str) -> Optional[str]:
        """Retorna o estado reportado pela Evolution API ('open', 'connecting', 'close') ou None em erro."""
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
        Executa uma consulta IQ real no WhatsApp (whatsappNumbers) para confirmar se o socket
        Baileys está realmente vivo e não em estado 'zumbi' (state='open' porém travado).
        """
        digits = "".join(ch for ch in str(owner_phone or "") if ch.isdigit())
        if len(digits) < 8:
            digits = "5577981070660"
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
        Reinicia suavemente o socket Baileys da instância SEM deslogar o WhatsApp
        (preserva a autenticação, zero necessidade de ler QR Code novamente).
        """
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
        Envia mensagem de texto via Evolution API com retry automático e auto-cura do socket Baileys
        caso falhe por erro de rede/5xx (instância travada/zumbi).
        """
        url = f"{self.base_url}/message/sendText/{instance}"
        payload = {
            "number": self._format_number(remote_jid),
            "text": text,
            "options": {
                "delay": 1000,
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
        """Envia foto/imagem nativa do produto no WhatsApp via Evolution API"""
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
        """Envia arquivo de áudio PTT/WhatsApp via Evolution API"""
        url = f"{self.base_url}/message/sendWhatsAppAudio/{instance}"
        number = self._format_number(remote_jid)

        clean_b64 = base64_audio.split(",")[-1] if "," in base64_audio else base64_audio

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
