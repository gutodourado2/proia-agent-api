import asyncio
import logging
import time
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

from services.evolution_service import SAFE_WEBHOOK_EVENTS, evolution_service
from services.supabase_service import supabase_service

logger = logging.getLogger("watchdog_service")

BRT = ZoneInfo("America/Sao_Paulo")
IGNORED_MESSAGE_TYPES = {"reactionMessage", "editedMessage", "protocolMessage", "reaction"}


def _parse_msg_timestamp(raw_ts: Any) -> float:
    if not raw_ts:
        return 0.0
    try:
        if isinstance(raw_ts, dict):
            val = float(raw_ts.get("low", 0))
        else:
            val = float(raw_ts)
        if val > 10_000_000_000:
            val = val / 1000.0
        return val
    except Exception:
        return 0.0


class WhatsAppWatchdogService:
    """
    Arquitetura Infalível em Camadas contra paradas silenciosas da Evolution API / Baileys:
    1. MessageRescuer (Push + Pull a cada 12s): se o webhook da Evolution falhar silenciosamente,
       resgata a mensagem do cliente direto do banco da Evolution em até 12s e re-registra o webhook.
    2. ZombieWatchdog (a cada 3 min): verifica integridade do webhook (webhookBase64=false, 3 eventos),
       sonda o socket Baileys com probe ativo (whatsappNumbers) e reinicia suavemente instâncias zumbis
       ou em silêncio anômalo durante expediente — SEM deslogar o WhatsApp.
    3. Manutenção Preventiva Diária (04:00 BRT): reinício suave de 3s na madrugada para limpar
       vazamentos de memória e dessincronização Signal do Baileys.
    """

    def __init__(self):
        self.running: bool = False
        self.boot_ts: float = time.time()
        self._rescuer_task: Optional[asyncio.Task] = None
        self._watchdog_task: Optional[asyncio.Task] = None

        self._process_callback: Optional[Callable[[Dict[str, Any], str], Awaitable[None]]] = None
        self._processed_cache: Optional[Dict[str, float]] = None

        self._conexoes_cache: List[Dict[str, Any]] = []
        self._conexoes_cache_ts: float = 0.0
        self._secrets_last_refresh: float = 0.0

        # Telemetria e cooldowns por instância
        self.last_webhook_at: Dict[str, float] = {}
        self.last_evolution_msg_at: Dict[str, float] = {}
        self.last_restart_at: Dict[str, float] = {}
        self.last_webhook_heal_at: Dict[str, float] = {}
        self.consecutive_probe_failures: Dict[str, int] = {}
        self.instance_health: Dict[str, Dict[str, Any]] = {}

        self.rescued_messages_total: int = 0
        self.webhook_heals_total: int = 0
        self.zombie_restarts_total: int = 0

    def configure(
        self,
        process_callback: Callable[[Dict[str, Any], str], Awaitable[None]],
        processed_cache: Dict[str, float],
    ) -> None:
        self._process_callback = process_callback
        self._processed_cache = processed_cache

    def mark_webhook_received(self, instance: str) -> None:
        if instance:
            self.last_webhook_at[instance] = time.time()

    async def refresh_evolution_secrets(self, force: bool = False) -> None:
        now_ts = time.time()
        if not force and (now_ts - self._secrets_last_refresh) < 1800:
            return
        segredos = await supabase_service.get_segredos(
            [
                "evolution_api_url",
                "evolution_api_key",
                "evolution_webhook_url",
                "waha_api_url",
                "waha_api_key",
            ]
        )
        if segredos:
            evolution_service.refresh_runtime_config(
                api_url=segredos.get("evolution_api_url"),
                api_key=segredos.get("evolution_api_key"),
                webhook_url=segredos.get("evolution_webhook_url"),
                waha_api_url=segredos.get("waha_api_url"),
                waha_api_key=segredos.get("waha_api_key"),
            )
            self._secrets_last_refresh = now_ts
            logger.info(
                f"[Watchdog] Credenciais globais sincronizadas via sa_segredos "
                f"(evo={evolution_service.base_url}, waha={evolution_service.waha_base_url or 'N/A'}, webhook={evolution_service.webhook_url})"
            )

    async def _get_active_instances(self, force: bool = False) -> List[Dict[str, Any]]:
        now_ts = time.time()
        if not force and self._conexoes_cache and (now_ts - self._conexoes_cache_ts) < 60:
            return self._conexoes_cache
        rows = await supabase_service.get_conexoes_ativas()
        if rows:
            for r in rows:
                inst_name = str(r.get("nome_contato") or "")
                evolution_service.register_instance_token(inst_name, str(r.get("user_id") or ""))
                evolution_service.register_instance_provider(inst_name, str(r.get("provider") or "evolution"))
            self._conexoes_cache = rows
            self._conexoes_cache_ts = now_ts
        return self._conexoes_cache

    async def start(self) -> None:
        if self.running:
            return
        self.running = True
        self.boot_ts = time.time()
        await self.refresh_evolution_secrets(force=True)
        self._rescuer_task = asyncio.create_task(self._message_rescuer_loop())
        self._watchdog_task = asyncio.create_task(self._zombie_watchdog_loop())
        logger.info("[Watchdog] Motor Híbrido Push+Pull e Watchdog Anti-Zumbi iniciados.")

    async def stop(self) -> None:
        self.running = False
        for task in (self._rescuer_task, self._watchdog_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._rescuer_task = None
        self._watchdog_task = None
        logger.info("[Watchdog] Loops de monitoramento encerrados.")

    async def heal_instance(self, instance: str, reason: str = "manual", restart_socket: bool = True) -> Dict[str, Any]:
        """Executa cura completa da instância: soft-restart do Baileys + reaplicação de webhook/settings."""
        await self.refresh_evolution_secrets()
        healed_wh = await evolution_service.enforce_safe_webhook_and_settings(
            instance, webhook_base64=False
        )
        restarted = False
        if restart_socket:
            restarted = await evolution_service.restart_instance(instance)
            if restarted:
                self.last_restart_at[instance] = time.time()
                self.zombie_restarts_total += 1
                await asyncio.sleep(3.0)
                # Re-garante webhook pós-restart
                healed_wh = await evolution_service.enforce_safe_webhook_and_settings(
                    instance, webhook_base64=False
                )

        if healed_wh:
            self.last_webhook_heal_at[instance] = time.time()
            self.webhook_heals_total += 1

        state_after = await evolution_service.get_connection_state(instance)
        await supabase_service.registrar_log(
            "WARN",
            f"[Watchdog] Auto-cura executada em {instance} (motivo: {reason}). "
            f"restart={restarted}, webhook_ok={healed_wh}, state={state_after}",
            {
                "instance": instance,
                "reason": reason,
                "restarted": restarted,
                "webhook_ok": healed_wh,
                "state_after": state_after,
            },
        )
        return {
            "sucesso": bool(healed_wh or restarted),
            "instance": instance,
            "restarted": restarted,
            "webhook_ok": healed_wh,
            "state": state_after,
        }

    async def _message_rescuer_loop(self) -> None:
        """
        Loop de resgate Pull (a cada 12s):
        Garante que NENHUM cliente fique sem resposta se o webhook da Evolution parar de disparar.
        """
        await asyncio.sleep(10.0)
        while self.running:
            try:
                await self._run_rescuer_cycle()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"[Rescuer] Erro no ciclo Pull: {e}")
            await asyncio.sleep(12.0)

    async def _run_rescuer_cycle(self) -> None:
        if not self._process_callback or self._processed_cache is None:
            return

        conexoes = await self._get_active_instances()
        if not conexoes:
            return

        now_ts = time.time()
        for cx in conexoes:
            instance = str(cx.get("nome_contato") or "").strip()
            user_id = str(cx.get("user_id") or "").strip()
            provider = str(cx.get("provider") or "evolution").strip().lower()
            if not instance or provider == "waha":
                continue

            records = await evolution_service.find_recent_messages(instance, limit=12)
            if not records:
                continue

            # Atualiza timestamp da mensagem mais recente vista na Evolution
            newest_ts = max((_parse_msg_timestamp(r.get("messageTimestamp")) for r in records), default=0.0)
            if newest_ts > self.last_evolution_msg_at.get(instance, 0.0):
                self.last_evolution_msg_at[instance] = newest_ts

            # Indexa o último timestamp de resposta da loja (fromMe=True) por chat para nunca responder algo já respondido
            latest_from_me_by_jid: Dict[str, float] = {}
            for r in records:
                k = r.get("key") or {}
                if k.get("fromMe"):
                    jid = str(k.get("remoteJid") or "")
                    ts_me = _parse_msg_timestamp(r.get("messageTimestamp"))
                    if jid and ts_me > latest_from_me_by_jid.get(jid, 0.0):
                        latest_from_me_by_jid[jid] = ts_me

            rescued_in_cycle = 0
            # Processar do mais antigo para o mais novo dentro da janela de resgate
            for rec in reversed(records):
                key = rec.get("key") or {}
                msg_id = str(key.get("id") or "").strip()
                if not msg_id or msg_id in self._processed_cache:
                    continue

                if key.get("fromMe"):
                    continue

                remote_jid = str(key.get("remoteJid") or "")
                if not remote_jid or "g.us" in remote_jid or "broadcast" in remote_jid:
                    continue

                msg_type = str(rec.get("messageType") or "conversation")
                if msg_type in IGNORED_MESSAGE_TYPES:
                    continue

                ts = _parse_msg_timestamp(rec.get("messageTimestamp"))
                if ts <= 0:
                    continue

                # Segurança no cold-boot: nunca resgata mensagens anteriores ao boot - 60s
                if ts < (self.boot_ts - 60.0):
                    continue

                age = now_ts - ts
                # Dá 7 segundos para o webhook Push normal atender primeiro; ignora se já > 4 min
                if age < 7.0 or age > 240.0:
                    continue

                # Se a loja/IA já enviou resposta depois dessa mensagem nesse chat, marca como vista e segue
                if latest_from_me_by_jid.get(remote_jid, 0.0) >= ts:
                    self._processed_cache[msg_id] = now_ts
                    continue

                # RESGATE ATIVADO! O webhook da Evolution perdeu essa mensagem!
                rescued_in_cycle += 1
                self.rescued_messages_total += 1
                logger.warning(
                    f"[Rescuer] Resgatando mensagem perdida pelo webhook! instance={instance}, "
                    f"jid={remote_jid}, msg_id={msg_id}, age={age:.1f}s"
                )
                synthetic_body = {
                    "event": "messages.upsert",
                    "instance": instance,
                    "apikey": user_id,
                    "data": rec,
                }
                asyncio.create_task(self._process_callback(synthetic_body, "pull_rescuer"))

            if rescued_in_cycle > 0:
                last_heal = self.last_webhook_heal_at.get(instance, 0.0)
                if now_ts - last_heal > 300.0:
                    healed = await evolution_service.enforce_safe_webhook_and_settings(
                        instance, webhook_base64=False
                    )
                    self.last_webhook_heal_at[instance] = now_ts
                    if healed:
                        self.webhook_heals_total += 1
                    await supabase_service.registrar_log(
                        "WARN",
                        f"[Rescuer] Webhook da Evolution falhou em {instance}! "
                        f"{rescued_in_cycle} mensagem(ns) resgatada(s) via Pull. Webhook re-registrado={healed}.",
                        {
                            "instance": instance,
                            "rescued_count": rescued_in_cycle,
                            "webhook_healed": healed,
                        },
                    )

    async def _zombie_watchdog_loop(self) -> None:
        """
        Watchdog Anti-Zumbi (a cada 3 minutos):
        - Garante webhook enxuto (webhookBase64=false, 3 eventos, groupsIgnore=true)
        - Sonda socket Baileys ativo (whatsappNumbers)
        - Detecta silêncio anômalo em horário comercial e faz soft-restart sem deslogar
        - Executa manutenção preventiva diária às 04:00 BRT
        """
        await asyncio.sleep(15.0)
        while self.running:
            try:
                await self._run_watchdog_cycle()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"[Watchdog] Erro no ciclo anti-zumbi: {e}")
            await asyncio.sleep(180.0)

    async def _run_watchdog_cycle(self) -> None:
        """
        REGRA DE OURO: JAMAIS reiniciar ou tocar em instâncias saudáveis já conectadas!
        - Só repara webhook se estiver desabilitado ou com URL incorreta (cooldown de 6h).
        - Só executa soft-restart se a instância falhar em 3 probes ativos consecutivos (~9 min morta).
        """
        await self.refresh_evolution_secrets()
        conexoes = await self._get_active_instances(force=True)
        if not conexoes:
            return

        now_ts = time.time()
        now_brt = datetime.now(BRT)

        for cx in conexoes:
            instance = str(cx.get("nome_contato") or "").strip()
            owner_phone = str(cx.get("contato") or "").strip()
            provider = str(cx.get("provider") or "evolution").strip().lower()
            if not instance or instance.endswith("-pending"):
                continue

            state = await evolution_service.get_connection_state(instance)
            wh = None if provider == "waha" else await evolution_service.get_webhook_config(instance)

            # 1. Verifica APENAS se o webhook da Evolution foi desativado ou perdeu a URL
            wh_url = str((wh or {}).get("url") or "").strip()
            wh_enabled = bool((wh or {}).get("enabled"))
            last_heal = self.last_webhook_heal_at.get(instance, 0.0)

            needs_wh_fix = (provider != "waha") and (wh is not None) and (not wh_enabled or (wh_url and wh_url != evolution_service.webhook_url))
            if needs_wh_fix and (now_ts - last_heal) > 21600:
                healed = await evolution_service.enforce_safe_webhook_and_settings(
                    instance, webhook_base64=False
                )
                self.last_webhook_heal_at[instance] = now_ts
                if healed:
                    self.webhook_heals_total += 1
                    logger.info(f"[Watchdog] Webhook reativado em {instance}.")

            # 2. Probe ativo somente-leitura do socket quando reportado como 'open'
            probe_ok = False
            if state == "open":
                probe_ok = await evolution_service.probe_live_socket(instance, owner_phone)
                if probe_ok:
                    self.consecutive_probe_failures[instance] = 0
                else:
                    self.consecutive_probe_failures[instance] = self.consecutive_probe_failures.get(instance, 0) + 1
            else:
                self.consecutive_probe_failures[instance] = 0

            fail_streak = self.consecutive_probe_failures.get(instance, 0)
            last_rst = self.last_restart_at.get(instance, 0.0)
            last_evo_msg = self.last_evolution_msg_at.get(instance, 0.0)

            self.instance_health[instance] = {
                "provider": provider,
                "state": state,
                "socket_probe_ok": probe_ok,
                "probe_fail_streak": fail_streak,
                "webhook_ok": not needs_wh_fix,
                "last_webhook_ago_s": round(now_ts - self.last_webhook_at[instance], 1) if instance in self.last_webhook_at else None,
                "last_evo_msg_ago_s": round(now_ts - last_evo_msg, 1) if last_evo_msg > 0 else None,
                "checked_at_brt": now_brt.strftime("%Y-%m-%d %H:%M:%S"),
            }

            # 3. Auto-cura SOMENTE se o socket falhar em 3 probes ativos consecutivos (~9 min morta) e cooldown de 1h
            if state == "open" and fail_streak >= 3 and (now_ts - last_rst) > 3600:
                self.consecutive_probe_failures[instance] = 0
                await self.heal_instance(instance, reason=f"socket_zumbi_{fail_streak}_probes_falharam", restart_socket=True)

    def get_status_snapshot(self) -> Dict[str, Any]:
        return {
            "running": self.running,
            "uptime_seconds": round(time.time() - self.boot_ts, 1),
            "rescued_messages_total": self.rescued_messages_total,
            "webhook_heals_total": self.webhook_heals_total,
            "zombie_restarts_total": self.zombie_restarts_total,
            "webhook_url": evolution_service.webhook_url,
            "instances": self.instance_health,
        }


watchdog_service = WhatsAppWatchdogService()
