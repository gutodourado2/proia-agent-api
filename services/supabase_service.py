import asyncio
import json
import logging
import re
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional
import httpx
from config import settings

logger = logging.getLogger("supabase_service")

class SupabaseService:
    def __init__(self):
        self.base_url = settings.SUPABASE_URL.rstrip('/')
        self.headers = {
            "apikey": settings.SUPABASE_SERVICE_ROLE_KEY,
            "Authorization": f"Bearer {settings.SUPABASE_SERVICE_ROLE_KEY}",
            "Content-Type": "application/json"
        }

    async def registrar_log(self, nivel: str, mensagem: str, detalhes: Optional[Dict[str, Any]] = None):
        """Grava logs e erros de tempo de execucao do Coolify diretamente no Supabase em tempo real"""
        nivel_upper = (nivel or "").upper()
        # Reduzir Disk IO no Supabase: mensagens rotineiras de webhook vao apenas pro log do container
        if nivel_upper == "INFO":
            if any(term in mensagem for term in ["Webhook recebido", "Mensagem ignorada", "Mensagem recebida"]):
                logger.info(f"[{nivel}] {mensagem}")
                return

        url = f"{self.base_url}/rest/v1/logs_agente"
        payload = {
            "nivel": nivel,
            "mensagem": mensagem,
            "detalhes": detalhes or {},
            "origem": "proia-agent-api"
        }
        async with httpx.AsyncClient(timeout=5.0) as client:
            try:
                await client.post(url, headers=self.headers, json=payload)
            except Exception as e:
                logger.error(f"Erro ao registrar log no Supabase: {e}")

    async def rpc(self, function_name: str, payload: Dict[str, Any]) -> Any:
        url = f"{self.base_url}/rest/v1/rpc/{function_name}"
        async with httpx.AsyncClient(timeout=30.0) as client:
            try:
                response = await client.post(url, headers=self.headers, json=payload)
                response.raise_for_status()
                return response.json()
            except Exception as e:
                logger.error(f"Erro ao chamar RPC {function_name}: {e}")
                await self.registrar_log("ERROR", f"Erro no RPC {function_name}", {"erro": str(e), "payload": payload})
                return {"erro": str(e), "sucesso": False}

    async def get_empresa_by_identifier(self, apikey: str = "", instance: str = "") -> Optional[Dict[str, Any]]:
        if apikey and len(apikey) > 20:
            try:
                url = f"{self.base_url}/rest/v1/empresa?user_id=eq.{apikey}&limit=1"
                async with httpx.AsyncClient(timeout=10.0) as client:
                    res = await client.get(url, headers=self.headers)
                    data = res.json()
                    if data:
                        return data[0]
            except Exception as e:
                logger.warning(f"Erro ao buscar empresa direta por user_id/apikey: {e}")

        search_target = instance or apikey
        if search_target:
            try:
                empresa_data = await self.rpc("get_empresa_by_instance", {"p_instance": search_target})
                if isinstance(empresa_data, dict) and empresa_data.get("user_id"):
                    return empresa_data
            except Exception as e:
                logger.warning(f"Erro ao buscar empresa via RPC: {e}")

        try:
            url_fallback = f"{self.base_url}/rest/v1/empresa?id=eq.43&limit=1"
            async with httpx.AsyncClient(timeout=10.0) as client:
                res_fb = await client.get(url_fallback, headers=self.headers)
                fb_data = res_fb.json()
                if fb_data:
                    return fb_data[0]
        except Exception as e:
            logger.error(f"Erro no fallback da empresa: {e}")
            
        return None

    async def get_produto_imagem(self, produto_id: int) -> Optional[Dict[str, Any]]:
        url = f"{self.base_url}/rest/v1/produtos?id=eq.{produto_id}&select=id,produto,imagem_url,preco&limit=1"
        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                res = await client.get(url, headers=self.headers)
                data = res.json()
                return data[0] if data else None
            except Exception as e:
                logger.error(f"Erro ao buscar imagem do produto {produto_id}: {e}")
                return None

    async def get_cliente_whatsapp(self, empresa_id: Any, telefone: str) -> Optional[Dict[str, Any]]:
        try:
            emp_id_str = str(empresa_id)
        except Exception:
            emp_id_str = "43"
        url = f"{self.base_url}/rest/v1/clientes_whatsapp?empresa_id=eq.{emp_id_str}&telefone=eq.{telefone}&limit=1"
        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                res = await client.get(url, headers=self.headers)
                data = res.json()
                return data[0] if data else None
            except Exception as e:
                logger.error(f"Erro ao buscar cliente_whatsapp: {e}")
                return None

    async def registrar_cliente_se_nao_existir(self, empresa_id: Any, telefone: str, nome: str) -> bool:
        url = f"{self.base_url}/rest/v1/clientes_whatsapp?on_conflict=empresa_id,telefone"
        headers = {**self.headers, "Prefer": "resolution=ignore-duplicates"}
        try:
            emp_id_numeric = int(empresa_id) if str(empresa_id).isdigit() else 43
        except Exception:
            emp_id_numeric = 43

        payload = {
            "empresa_id": emp_id_numeric,
            "telefone": telefone,
            "nome": f"{nome} - WhatsApp",
        }
        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                res = await client.post(url, headers=headers, json=payload)
                if res.status_code >= 400:
                    logger.warning(f"Status {res.status_code} ao garantir cliente_whatsapp: {res.text[:200]}")
                    return False
                return True
            except Exception as e:
                logger.error(f"Erro ao registrar cliente whatsapp: {e}")
                return False

    async def set_transbordo_humano(self, empresa_id: Any, telefone: str, status: bool = True) -> bool:
        try:
            emp_id_str = str(empresa_id)
        except Exception:
            emp_id_str = "43"
        clean_phone = telefone.replace("@s.whatsapp.net", "").strip() if telefone else ""
        url = f"{self.base_url}/rest/v1/clientes_whatsapp?empresa_id=eq.{emp_id_str}&or=(telefone.eq.{clean_phone},telefone.eq.{clean_phone}@s.whatsapp.net)"
        
        now_dt = datetime.now(timezone.utc)
        payload = {"transbordo_humano": status}
        if status:
            payload["transbordo_at"] = now_dt.isoformat()
            payload["pausa_ia_ate"] = (now_dt + timedelta(hours=1)).isoformat()
            payload["transbordo_motivo"] = "Transbordo automatico acionado pelo agente"
        else:
            payload["transbordo_resolvido_at"] = now_dt.isoformat()
            payload["pausa_ia_ate"] = None

        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                res = await client.patch(url, headers=self.headers, json=payload)
                return res.status_code < 300
            except Exception as e:
                logger.error(f"Erro ao atualizar transbordo: {e}")
                return False

    # --- AGENT TOOLS INTERFACE ---

    async def buscar_produtos(self, p_empresa_id: Any, p_busca: Optional[str] = None, p_categoria: Optional[str] = None, p_apenas_disponivel: bool = True):
        payload = {
            "p_empresa_id": str(p_empresa_id),
            "p_busca": p_busca or None,
            "p_categoria": p_categoria or None,
            "p_apenas_disponivel": p_apenas_disponivel
        }
        raw = await self.rpc("buscar_produtos", payload)
        if isinstance(raw, list) and len(raw) > 0 and isinstance(raw[0], dict) and "buscar_produtos" in raw[0]:
            return raw[0]["buscar_produtos"]
        return raw

    async def listar_categorias(self, p_empresa_id: Any):
        raw = await self.rpc("listar_categorias", {"p_empresa_id": str(p_empresa_id)})
        if isinstance(raw, list) and len(raw) > 0 and isinstance(raw[0], dict) and "listar_categorias" in raw[0]:
            return raw[0]["listar_categorias"]
        return raw

    async def info_empresa(self, p_empresa_id: Any):
        emp_id_str = str(p_empresa_id) if p_empresa_id else "43"
        return await self.rpc("info_empresa", {"p_empresa_id": emp_id_str})

    async def buscar_enderecos_cliente(self, p_telefone: str):
        raw = await self.rpc("buscar_enderecos_cliente", {"p_telefone": str(p_telefone)})
        if isinstance(raw, list) and len(raw) > 0 and isinstance(raw[0], dict) and "buscar_enderecos_cliente" in raw[0]:
            return raw[0]["buscar_enderecos_cliente"]
        return raw

    async def calcular_entrega_completa(self, p_empresa_id: Any, p_endereco: str):
        emp_id_str = str(p_empresa_id) if p_empresa_id else "43"
        return await self.rpc("calcular_entrega_completa", {"p_empresa_id": emp_id_str, "p_endereco": str(p_endereco)})

    async def buscar_adicionais_produto(self, p_produto_id: int):
        raw = await self.rpc("buscar_adicionais_produto", {"p_produto_id": int(p_produto_id)})
        if isinstance(raw, list) and len(raw) > 0 and isinstance(raw[0], dict) and "buscar_adicionais_produto" in raw[0]:
            return raw[0]["buscar_adicionais_produto"]
        return raw

    async def criar_pedido_completo(self, payload: Dict[str, Any]):
        raw = await self.rpc("criar_pedido_completo", payload)
        if isinstance(raw, list) and len(raw) > 0 and isinstance(raw[0], dict) and "criar_pedido_completo" in raw[0]:
            return raw[0]["criar_pedido_completo"]
        return raw

    async def consultar_pedido(self, p_pedido_id: int):
        return await self.rpc("consultar_pedido", {"p_pedido_id": int(p_pedido_id)})

    async def get_pedido_by_id(self, empresa_id: Any, pedido_id: int) -> Optional[Dict[str, Any]]:
        try:
            emp_id = int(empresa_id) if str(empresa_id).isdigit() else 43
            url = f"{self.base_url}/rest/v1/pedidos?id=eq.{int(pedido_id)}&empresa_id=eq.{emp_id}&limit=1"
            async with httpx.AsyncClient(timeout=5.0) as client:
                res = await client.get(url, headers=self.headers)
                if res.status_code == 200:
                    data = res.json()
                    if isinstance(data, list) and len(data) > 0:
                        return data[0]
        except Exception as e:
            logger.warning(f"Erro ao buscar pedido #{pedido_id}: {e}")
        return None

    async def get_pedido_ativo_hoje(
        self,
        empresa_id: Any,
        telefone: str,
        data_hoje_iso: Optional[str] = None,
        max_hours: int = 3
    ) -> Optional[Dict[str, Any]]:
        """
        Busca APENAS pedido ativo do cliente feito HOJE (dentro das últimas `max_hours` horas).
        Garante que pedidos de dias anteriores (ex: #1140) jamais sejam tratados como abertos.
        """
        try:
            emp_id = int(empresa_id) if str(empresa_id).isdigit() else 43
            tel_limpo = re.sub(r'\D', '', str(telefone))
            tel_busca = tel_limpo[-8:] if len(tel_limpo) >= 8 else tel_limpo
            if not tel_busca:
                return None

            now_utc = datetime.now(timezone.utc)
            cutoff_iso = (now_utc - timedelta(hours=max_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")

            url = (
                f"{self.base_url}/rest/v1/pedidos"
                f"?empresa_id=eq.{emp_id}"
                f"&telefone_cliente=ilike.*{tel_busca}*"
                f"&created_at=gte.{cutoff_iso}"
                f"&status=in.(1,2,3)"
                f"&order=id.desc&limit=1"
            )
            if data_hoje_iso:
                url += f"&data=eq.{data_hoje_iso}"

            async with httpx.AsyncClient(timeout=5.0) as client:
                res = await client.get(url, headers=self.headers)
                if res.status_code != 200:
                    logger.warning(f"Erro HTTP {res.status_code} ao buscar pedido ativo de hoje: {res.text[:200]}")
                    return None

                data = res.json()
                if not isinstance(data, list) or len(data) == 0:
                    return None

                pedido = data[0]
                ped_id = pedido.get("id")

                # Calcular minutos desde a criação
                created_raw = pedido.get("created_at")
                minutos_desde_criacao = 0.0
                if created_raw:
                    try:
                        created_dt = datetime.fromisoformat(str(created_raw).replace("Z", "+00:00"))
                        minutos_desde_criacao = max(0.0, (now_utc - created_dt).total_seconds() / 60.0)
                    except Exception:
                        pass
                pedido["minutos_desde_criacao"] = round(minutos_desde_criacao, 1)

                # Buscar os itens atuais desse pedido para que qualquer atualização preserve os itens anteriores
                if ped_id:
                    try:
                        itens_url = (
                            f"{self.base_url}/rest/v1/itens_pedido"
                            f"?pedido_id=eq.{ped_id}"
                            f"&select=id,produto_id,quantidade,preco_unitario,subtotal,produto_nome,itens_pedido_adicionais(opcao_adicional_id)"
                        )
                        res_itens = await client.get(itens_url, headers=self.headers)
                        if res_itens.status_code == 200 and isinstance(res_itens.json(), list):
                            pedido["itens_atuais"] = res_itens.json()
                        else:
                            pedido["itens_atuais"] = []
                    except Exception:
                        pedido["itens_atuais"] = []

                return pedido
        except Exception as e:
            logger.warning(f"Erro ao buscar pedido ativo de hoje do cliente: {e}")
        return None

    async def get_ultimo_pedido_cliente(self, empresa_id: Any, telefone: str) -> Optional[Dict[str, Any]]:
        return await self.get_pedido_ativo_hoje(empresa_id, telefone, max_hours=3)

    async def atualizar_pedido_completo(self, payload: Dict[str, Any]):
        raw = await self.rpc("atualizar_pedido_completo", payload)
        if isinstance(raw, list) and len(raw) > 0 and isinstance(raw[0], dict) and "atualizar_pedido_completo" in raw[0]:
            return raw[0]["atualizar_pedido_completo"]
        return raw

    async def registrar_transbordo(self, p_empresa_id: Any, p_telefone: str, p_nome_cliente: str, p_motivo: str, p_mensagem_contexto: str, p_instancia: str):
        emp_id_str = str(p_empresa_id) if p_empresa_id else "43"
        try:
            emp_id_numeric = int(emp_id_str) if emp_id_str.isdigit() else 43
        except Exception:
            emp_id_numeric = 43

        payload = {
            "p_empresa_id": emp_id_numeric,
            "p_telefone": str(p_telefone),
            "p_nome_cliente": str(p_nome_cliente),
            "p_motivo": str(p_motivo),
            "p_mensagem_contexto": str(p_mensagem_contexto),
            "p_instancia": str(p_instancia),
            "p_origem_transbordo": "IA_AGENT"
        }
        await self.set_transbordo_humano(emp_id_numeric, p_telefone, True)
        return await self.rpc("registrar_transbordo", payload)

    async def get_segredos(self, chaves: List[str]) -> Dict[str, str]:
        """Lê segredos operacionais (ex.: evolution_api_key, evolution_webhook_url) da tabela sa_segredos."""
        if not chaves:
            return {}
        in_list = ",".join(chaves)
        url = f"{self.base_url}/rest/v1/sa_segredos?chave=in.({in_list})&select=chave,valor"
        async with httpx.AsyncClient(timeout=8.0) as client:
            try:
                res = await client.get(url, headers=self.headers)
                if res.status_code == 200:
                    rows = res.json()
                    if isinstance(rows, list):
                        return {
                            str(r["chave"]).strip(): str(r["valor"]).strip()
                            for r in rows
                            if r.get("chave") and r.get("valor")
                        }
            except Exception as e:
                logger.warning(f"Erro ao ler sa_segredos: {e}")
        return {}

    async def get_conexoes_ativas(self) -> List[Dict[str, Any]]:
        """Retorna todas as instâncias WhatsApp marcadas como Conectado via RPC segura (funciona com anon ou service_role)."""
        try:
            rpc_rows = await self.rpc("agente_listar_conexoes_ativas", {})
            if isinstance(rpc_rows, list) and len(rpc_rows) > 0:
                return rpc_rows
        except Exception as e:
            logger.warning(f"Erro na RPC agente_listar_conexoes_ativas: {e}")

        url = (
            f"{self.base_url}/rest/v1/conexoes"
            f"?conectado=eq.Conectado&select=id,nome_contato,contato,user_id,emp_id,conectado"
        )
        async with httpx.AsyncClient(timeout=8.0) as client:
            try:
                res = await client.get(url, headers=self.headers)
                if res.status_code == 200:
                    rows = res.json()
                    if isinstance(rows, list):
                        return rows
            except Exception as e:
                logger.warning(f"Erro ao listar conexoes ativas via REST: {e}")
        return []

    async def update_conexao_status(self, nome_contato: str, conectado: str) -> bool:
        """Sincroniza o status de conexão da instância na tabela conexoes."""
        if not nome_contato:
            return False
        url = f"{self.base_url}/rest/v1/conexoes?nome_contato=eq.{nome_contato}"
        async with httpx.AsyncClient(timeout=8.0) as client:
            try:
                res = await client.patch(url, headers=self.headers, json={"conectado": conectado})
                return res.status_code < 300
            except Exception as e:
                logger.warning(f"Erro ao atualizar status da conexao {nome_contato}: {e}")
                return False

    async def get_empresa_by_slug_or_id(self, slug: str = "", empresa_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """Resolve a loja pelo ID numérico ou slug público para o ProIA Chat Web."""
        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                if empresa_id:
                    url = f"{self.base_url}/rest/v1/empresa?id=eq.{int(empresa_id)}&limit=1"
                elif slug:
                    clean_slug = str(slug).strip().lower()
                    url = f"{self.base_url}/rest/v1/empresa?slug=eq.{clean_slug}&limit=1"
                else:
                    return None
                res = await client.get(url, headers=self.headers)
                if res.status_code == 200:
                    data = res.json()
                    if isinstance(data, list) and data:
                        return data[0]
            except Exception as e:
                logger.error(f"Erro ao buscar empresa webchat ({slug or empresa_id}): {e}")
        return None

    async def save_webchat_message(
        self,
        empresa_id: int,
        telefone: str,
        role: str,
        conteudo: str,
        tipo: str = "text",
        payload_json: Optional[Dict[str, Any]] = None,
        lida: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Grava mensagem leve (somente texto/JSON, zero Base64) em public.chat_mensagens."""
        url = f"{self.base_url}/rest/v1/chat_mensagens"
        headers = {**self.headers, "Prefer": "return=representation"}
        payload = {
            "empresa_id": int(empresa_id),
            "telefone": str(telefone).strip(),
            "role": role,
            "conteudo": str(conteudo or "").strip(),
            "tipo": tipo or "text",
            "payload_json": payload_json or {},
            "lida": bool(lida),
        }
        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                res = await client.post(url, headers=headers, json=payload)
                if res.status_code < 300:
                    rows = res.json()
                    return rows[0] if isinstance(rows, list) and rows else None
                logger.warning(f"save_webchat_message HTTP {res.status_code}: {res.text[:200]}")
            except Exception as e:
                logger.error(f"Erro em save_webchat_message: {e}")
        return None

    async def touch_webchat_cliente(
        self,
        empresa_id: int,
        telefone: str,
        nome: str,
        ultima_mensagem: str,
        increment_unread: bool = False,
    ) -> None:
        """Garante cadastro do cliente em clientes_whatsapp e atualiza prévia/não lidas do Inbox."""
        phone = str(telefone).strip()
        if not phone:
            return
        await self.registrar_cliente_se_nao_existir(empresa_id, phone, nome or "Cliente")
        existing = await self.get_cliente_whatsapp(empresa_id, phone)
        current_unread = int((existing or {}).get("nao_lidas") or 0)
        new_unread = (current_unread + 1) if increment_unread else current_unread

        patch_payload: Dict[str, Any] = {
            "ultimo_contato_at": datetime.now(timezone.utc).isoformat(),
            "ultima_mensagem": str(ultima_mensagem or "")[:180],
            "nao_lidas": new_unread,
            "canal_origem": "webchat",
        }
        if nome and nome.strip() and nome.strip().lower() != "cliente":
            patch_payload["nome"] = nome.strip()

        url = f"{self.base_url}/rest/v1/clientes_whatsapp?empresa_id=eq.{int(empresa_id)}&telefone=eq.{phone}"
        async with httpx.AsyncClient(timeout=8.0) as client:
            try:
                await client.patch(url, headers=self.headers, json=patch_payload)
            except Exception as e:
                logger.warning(f"Erro ao atualizar clientes_whatsapp webchat: {e}")

    async def has_recent_webchat_message(
        self,
        empresa_id: int,
        telefone: str,
        role: Optional[str] = None,
        tipo: Optional[str] = None,
        reason: Optional[str] = None,
        minutes: int = 30,
    ) -> bool:
        """Verifica se já existe mensagem recente no chat (usado para cooldown anti-spam e detecção de humano ativo)."""
        tel_limpo = re.sub(r'\D', '', str(telefone or ''))
        last8 = tel_limpo[-8:] if len(tel_limpo) >= 8 else tel_limpo
        if not last8:
            return False

        cutoff_iso = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
        url = (
            f"{self.base_url}/rest/v1/chat_mensagens"
            f"?empresa_id=eq.{int(empresa_id)}"
            f"&telefone=ilike.*{last8}"
            f"&created_at=gte.{cutoff_iso}"
            f"&select=id,role,tipo,payload_json"
            f"&order=id.desc&limit=5"
        )
        if role:
            url += f"&role=eq.{role}"
        if tipo:
            url += f"&tipo=eq.{tipo}"

        async with httpx.AsyncClient(timeout=5.0) as client:
            try:
                res = await client.get(url, headers=self.headers)
                if res.status_code != 200:
                    return False
                rows = res.json()
                if not isinstance(rows, list) or not rows:
                    return False
                if reason:
                    return any(
                        isinstance(r.get("payload_json"), dict) and r["payload_json"].get("reason") == reason
                        for r in rows
                    )
                return True
            except Exception as e:
                logger.warning(f"Erro em has_recent_webchat_message: {e}")
                return False

    async def count_recent_orders_for_phone(self, empresa_id: int, telefone: str, hours: int = 2) -> int:
        """Conta quantos pedidos o telefone criou nas últimas N horas (trava anti-fraude contra robôs)."""
        tel_limpo = re.sub(r'\D', '', str(telefone or ''))
        last8 = tel_limpo[-8:] if len(tel_limpo) >= 8 else tel_limpo
        if not last8:
            return 0
        cutoff_iso = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        url = (
            f"{self.base_url}/rest/v1/pedidos"
            f"?empresa_id=eq.{int(empresa_id)}"
            f"&telefone_cliente=ilike.*{last8}"
            f"&created_at=gte.{cutoff_iso}"
            f"&select=id"
            f"&limit=10"
        )
        async with httpx.AsyncClient(timeout=5.0) as client:
            try:
                res = await client.get(url, headers=self.headers)
                if res.status_code == 200 and isinstance(res.json(), list):
                    return len(res.json())
            except Exception as e:
                logger.warning(f"Erro em count_recent_orders_for_phone: {e}")
        return 0

    async def get_ultimo_pedido_cliente(self, empresa_id: int, telefone: str) -> Optional[Dict[str, Any]]:
        """Busca o pedido mais recente do cliente nessa loja."""
        tel_limpo = re.sub(r'\D', '', str(telefone or ''))
        last8 = tel_limpo[-8:] if len(tel_limpo) >= 8 else tel_limpo
        if not last8:
            return None
        url = (
            f"{self.base_url}/rest/v1/pedidos"
            f"?empresa_id=eq.{int(empresa_id)}"
            f"&telefone_cliente=ilike.*{last8}"
            f"&select=id,valor_total,status,created_at,nome_cliente,cpf_nota"
            f"&order=id.desc&limit=1"
        )
        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                res = await client.get(url, headers=self.headers)
                rows = res.json() if res.status_code == 200 else []
                return rows[0] if isinstance(rows, list) and rows else None
            except Exception as e:
                logger.warning(f"Erro em get_ultimo_pedido_cliente: {e}")
                return None

    async def emitir_ou_obter_cupom_fiscal(
        self,
        empresa_id: int,
        pedido_id: int,
        cpf_cliente: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Chama a Edge Function fiscal-api para emitir (ou obter já emitida) a NFC-e do pedido e enfileirar na térmica."""
        emp_id = int(empresa_id)
        ped_id = int(pedido_id)
        cpf_digits = re.sub(r'\D', '', str(cpf_cliente or ''))

        async with httpx.AsyncClient(timeout=35.0) as client:
            # 1. Verifica se o módulo fiscal está liberado pelo SuperAdmin e ativo (ou em modo simulacao/Sandbox)
            emp_url = f"{self.base_url}/rest/v1/empresa?id=eq.{emp_id}&select=fiscal_liberado&limit=1"
            cfg_url = f"{self.base_url}/rest/v1/empresa_fiscal?empresa_id=eq.{emp_id}&select=ativo,ambiente&limit=1"
            emp_res, cfg_res = await asyncio.gather(
                client.get(emp_url, headers=self.headers),
                client.get(cfg_url, headers=self.headers),
            )
            emp_rows = emp_res.json() if emp_res.status_code == 200 else []
            emp_row = emp_rows[0] if isinstance(emp_rows, list) and emp_rows else None
            cfg_rows = cfg_res.json() if cfg_res.status_code == 200 else []
            cfg = cfg_rows[0] if isinstance(cfg_rows, list) and cfg_rows else None

            fiscal_liberado = bool(emp_row and emp_row.get("fiscal_liberado"))
            ambiente = str((cfg or {}).get("ambiente") or "").lower()
            fiscal_ativo = bool(cfg and (cfg.get("ativo") or ambiente == "simulacao"))

            if not fiscal_liberado or not fiscal_ativo:
                return {
                    "sucesso": False,
                    "erro": "FISCAL_INATIVO",
                    "mensagem": "Esta loja ainda não está com a emissão de Cupom Fiscal (NFC-e) ativada.",
                }

            # 2. Se CPF foi informado, salva em pedidos.cpf_nota
            if len(cpf_digits) in (11, 14):
                try:
                    await client.patch(
                        f"{self.base_url}/rest/v1/pedidos?id=eq.{ped_id}&empresa_id=eq.{emp_id}",
                        headers=self.headers,
                        json={"cpf_nota": cpf_digits},
                    )
                except Exception as e_cpf:
                    logger.warning(f"Aviso ao gravar cpf_nota no pedido #{ped_id}: {e_cpf}")

            # 3. Chama Edge Function fiscal-api com autenticação interna (fiscal_api_key de sa_segredos)
            segredos = await self.get_segredos(["fiscal_api_key"])
            fiscal_internal_key = str(segredos.get("fiscal_api_key") or "").strip() or settings.SUPABASE_SERVICE_ROLE_KEY
            fn_url = f"{self.base_url}/functions/v1/fiscal-api"
            fn_headers = {
                "Content-Type": "application/json",
                "apikey": settings.SUPABASE_SERVICE_ROLE_KEY,
                "Authorization": f"Bearer {settings.SUPABASE_SERVICE_ROLE_KEY}",
                "x-internal-key": fiscal_internal_key,
            }
            payload: Dict[str, Any] = {
                "action": "emitir_nfce",
                "empresa_id": emp_id,
                "pedido_id": ped_id,
            }
            if len(cpf_digits) in (11, 14):
                payload["cliente_cpf"] = cpf_digits

            resp = await client.post(fn_url, headers=fn_headers, json=payload)
            data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
            if resp.status_code >= 400 or not data.get("sucesso"):
                return {
                    "sucesso": False,
                    "erro": data.get("erro") or f"Falha HTTP {resp.status_code} ao emitir cupom fiscal.",
                }
            return data

supabase_service = SupabaseService()
