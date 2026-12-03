"""
Mini-API HTTP para expor o diagnóstico estatístico de servidores (diagnosticoServidor.py)
entre instâncias EC2 separadas sem dependências externas além das já usadas pelo script.

Rotas:
  - GET /health
  - GET /diagnostico?servidor_id=1
  - GET /diagnostico?servidor_ids=1,2,3
"""

import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pandas as pd

# Garante importação do módulo diagnosticoServidor na mesma pasta
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import diagnosticoServidor as diag  # noqa: E402


def _executar_analise_json(servidor_id: int | None = None, servidor_ids: list[int] | None = None) -> tuple[int, dict]:
    ids_alvo = None
    if servidor_id is not None:
        ids_alvo = [servidor_id]
    elif servidor_ids:
        ids_alvo = servidor_ids

    conexao = None
    try:
        conexao = diag.conectar_banco()
        df_servidores, df_bruto = diag.consultar_dados(conexao, servidor_ids=ids_alvo)
        df_validos, _ = diag.estruturar_e_validar_dados(df_bruto)
        df_alertas = diag.filtrar_registros_alerta(df_validos)

        # Modo lote (dashboardMelissa)
        if servidor_id is None:
            lista_payloads = []
            if not df_servidores.empty:
                for sid in sorted(df_servidores["id_servidor"].unique()):
                    sid_int = int(sid)
                    df_s = df_servidores[df_servidores["id_servidor"] == sid_int].copy()
                    df_v = df_validos[df_validos["id_servidor"] == sid_int].copy()
                    df_a = df_alertas[df_alertas["id_servidor"] == sid_int].copy()

                    agora_s = pd.Timestamp.now()
                    df_ar = diag.filtrar_alertas_recentes(df_a, minutos=30, agora=agora_s)

                    rels = diag.analisar_servidores(df_s, df_v, df_ar)
                    if rels:
                        p = diag.gerar_payload_json(
                            relatorio=rels[0],
                            df_alertas_recentes=df_ar,
                            minutos=30,
                        )
                        p["gerado_em"] = agora_s
                        lista_payloads.append(p)

            return 200, {
                "sucesso": True,
                "servidores": lista_payloads,
            }

        # Modo servidor único (diagnostico.html)
        df_servidor = df_servidores[df_servidores["id_servidor"] == servidor_id].copy()
        if df_servidor.empty:
            return 404, {
                "sucesso": False,
                "erro": f"Servidor com ID {servidor_id} não encontrado.",
            }

        df_validos_servidor = df_validos[df_validos["id_servidor"] == servidor_id].copy()
        df_alertas_servidor = df_alertas[df_alertas["id_servidor"] == servidor_id].copy()

        agora = pd.Timestamp.now()
        df_alertas_recentes = diag.filtrar_alertas_recentes(
            df_alertas_servidor,
            minutos=30,
            agora=agora,
        )

        relatorios = diag.analisar_servidores(
            df_servidor,
            df_validos_servidor,
            df_alertas_recentes,
        )
        payload = diag.gerar_payload_json(
            relatorio=relatorios[0],
            df_alertas_recentes=df_alertas_recentes,
            minutos=30,
        )
        payload["gerado_em"] = agora
        return 200, payload

    except Exception as erro:
        return 500, {
            "sucesso": False,
            "erro": str(erro),
        }
    finally:
        if conexao is not None and conexao.is_connected():
            conexao.close()


class DiagnosticoHTTPHandler(BaseHTTPRequestHandler):
    def _enviar_json(self, status_code: int, payload: dict) -> None:
        corpo = json.dumps(
            payload,
            ensure_ascii=False,
            default=diag.converter_para_json,
            allow_nan=False,
        ).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        self.end_headers()
        self.wfile.write(corpo)

    def _validar_token(self) -> bool:
        token_esperado = (os.getenv("DIAGNOSTICO_API_TOKEN") or "").strip()
        if not token_esperado:
            return True
        token_recebido = (self.headers.get("X-API-Key") or "").strip()
        return token_recebido == token_esperado

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        rota = parsed.path.rstrip("/") or "/"

        if rota == "/health":
            self._enviar_json(200, {"sucesso": True, "status": "online"})
            return

        if rota != "/diagnostico":
            self._enviar_json(404, {"sucesso": False, "erro": "Rota não encontrada."})
            return

        if not self._validar_token():
            self._enviar_json(401, {"sucesso": False, "erro": "Token de autenticação inválido."})
            return

        qs = parse_qs(parsed.query)
        servidor_id = None
        servidor_ids = None

        if "servidor_id" in qs and qs["servidor_id"]:
            raw_id = qs["servidor_id"][0].strip()
            if not raw_id.isdigit():
                self._enviar_json(400, {"sucesso": False, "erro": "Parâmetro servidor_id inválido."})
                return
            servidor_id = int(raw_id)
        elif "servidor_ids" in qs and qs["servidor_ids"]:
            raw_ids = qs["servidor_ids"][0]
            servidor_ids = [int(p.strip()) for p in raw_ids.split(",") if p.strip().isdigit()]

        status_code, payload = _executar_analise_json(
            servidor_id=servidor_id,
            servidor_ids=servidor_ids,
        )
        self._enviar_json(status_code, payload)

    def log_message(self, format: str, *args) -> None:
        sys.stdout.write(f"[apiDiagnostico] {self.address_string()} - {format % args}\n")
        sys.stdout.flush()


def main() -> None:
    diag.carregar_configuracao_env()
    host = os.getenv("DIAGNOSTICO_API_HOST", "0.0.0.0")
    port = int(os.getenv("DIAGNOSTICO_API_PORT", "5000"))

    servidor = ThreadingHTTPServer((host, port), DiagnosticoHTTPHandler)
    print(f"API de Diagnóstico Python rodando em http://{host}:{port}")
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\nEncerrando API de Diagnóstico Python...")
    finally:
        servidor.server_close()


if __name__ == "__main__":
    main()
