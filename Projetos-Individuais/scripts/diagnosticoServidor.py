import math
import os
import sys
import unicodedata

# Força codificação UTF-8 nos fluxos de saída padrão no Windows para evitar corrupção de acentos (?)
if sys.platform == "win32":
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

from dataclasses import dataclass, asdict
from pathlib import Path
import argparse
import json

import mysql.connector
import pandas as pd
from dotenv import load_dotenv


TOLERANCIA_TEMPO = pd.Timedelta(seconds=30)
MIN_PARES_CONFIABILIDADE = 30

PARES_METRICAS = [
    (
        "Uso de CPU x Temperatura da CPU",
        "Porcentagem de Uso (%)",
        "Temperatura (Celsius)",
        "cpu_temp",
    ),
    (
        "Uso de CPU x Uso de RAM",
        "Porcentagem de Uso (%)",
        "Uso da Memoria (%)",
        "cpu_ram",
    ),
    (
        "Uso de CPU x Latência de Rede",
        "Porcentagem de Uso (%)",
        "Latencia (ms)",
        "cpu_latencia",
    ),
    (
        "Espaço em Disco Utilizado x Espaço Disponível",
        "Espaco em uso (%)",
        "Espaco disponivel (%)",
        "disco",
    ),
]

LIMITES_VALIDOS_METRICA = {
    "Porcentagem de Uso (%)": (0.0, 100.0),
    "Uso da Memoria (%)": (0.0, 100.0),
    "Espaco em uso (%)": (0.0, 100.0),
    "Espaco disponivel (%)": (0.0, 100.0),
    "Temperatura (Celsius)": (-10.0, 150.0),
    "Latencia (ms)": (0.0, None),
}

CATEGORIAS_ALERTA_RELEVANTES = {
    "moderado": "Moderado",
    "critico": "Crítico",
}

COLUNAS_CONSULTA = [
    "id_registro",
    "id_servidor",
    "tipo_servidor",
    "ip_servidor",
    "componente",
    "metrica",
    "valor",
    "dt_hora",
    "id_alerta",
    "categoria_alerta",
    "descricao_alerta",
]


@dataclass
class ResultadoCorrelacao:
    titulo: str
    metrica_x: str
    metrica_y: str
    chave: str
    qtd_x_validos: int
    qtd_y_validos: int
    qtd_pares: int
    qtd_descartados_tempo: int
    inicio_periodo: pd.Timestamp | None
    fim_periodo: pd.Timestamp | None
    correlacao: float | None
    direcao: str | None
    intensidade: str | None
    media_x: float | None
    media_y: float | None
    interpretacao: str
    diagnostico_valido: bool
    motivo_indisponibilidade: str | None = None


@dataclass
class ResumoAlertasServidor:
    total_registros_alerta: int
    qtd_criticos: int
    qtd_moderados: int
    por_metrica: list[dict]
    correlacoes_em_alerta: list[ResultadoCorrelacao]


def carregar_configuracao_env() -> Path:
    base = Path(__file__).resolve().parent
    possiveis = [
        base.parent.parent / ".env.dev",
        base.parent.parent / ".env",
        base.parent / ".env.dev",
        base.parent / ".env",
        Path.cwd() / ".env.dev",
        Path.cwd() / ".env",
    ]
    for p in possiveis:
        if p.is_file():
            load_dotenv(p)
            return p
    return base


def conectar_banco():
    carregar_configuracao_env()
    db_name = os.getenv("DB_NAME") or os.getenv("DB_DATABASE") or "sorvesys_db"
    return mysql.connector.connect(
        host=os.getenv("DB_HOST", "localhost"),
        port=int(os.getenv("DB_PORT", 3306)),
        user=os.getenv("DB_USER", "root"),
        password=os.getenv("DB_PASSWORD", ""),
        database=db_name,
        charset="utf8mb4",
        use_unicode=True,
        connection_timeout=15,
    )


def consultar_dados(
    conexao,
    servidor_ids: list[int] | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Consulta os servidores e o histórico de monitoramento no MySQL,
    filtrando por servidor_ids quando informado para evitar full scan desnecessário.
    """
    ids_filtrados = sorted({int(sid) for sid in servidor_ids}) if servidor_ids else []
    placeholders = ", ".join(["%s"] * len(ids_filtrados))
    clausula_where = f"WHERE s.id IN ({placeholders})" if ids_filtrados else ""

    sql_servidores = f"""
        SELECT
            s.id AS id_servidor,
            s.tipo AS tipo_servidor,
            s.ip AS ip_servidor
        FROM servidor AS s
        {clausula_where}
        ORDER BY s.id
    """

    sql_registros = f"""
        SELECT
            r.id AS id_registro,
            s.id AS id_servidor,
            s.tipo AS tipo_servidor,
            s.ip AS ip_servidor,
            c.nome AS componente,
            m.tipo AS metrica,
            r.valor,
            r.dt_hora,
            a.id AS id_alerta,
            a.categoria AS categoria_alerta,
            a.descricao AS descricao_alerta
        FROM registro_monitoramento AS r
        INNER JOIN config AS cfg
            ON cfg.id = r.fk_config
        INNER JOIN servidor AS s
            ON s.id = cfg.fk_servidor
        INNER JOIN componente AS c
            ON c.id = cfg.fk_componente
        INNER JOIN metrica AS m
            ON m.id = r.fk_metrica
        LEFT JOIN alerta AS a
            ON a.fk_registro = r.id
        {clausula_where}
        ORDER BY s.id, r.dt_hora, r.id
    """

    cursor = conexao.cursor()
    try:
        params = tuple(ids_filtrados) if ids_filtrados else None
        cursor.execute(sql_servidores, params)
        servidores = cursor.fetchall()
        df_servidores = pd.DataFrame(
            servidores, columns=["id_servidor", "tipo_servidor", "ip_servidor"]
        )

        cursor.execute(sql_registros, params)
        registros = cursor.fetchall()
        df_registros = pd.DataFrame(registros, columns=COLUNAS_CONSULTA)
    finally:
        cursor.close()

    return df_servidores, df_registros


def _normalizar_categoria_alerta(valor) -> str | None:
    if pd.isna(valor):
        return None
    texto = str(valor).strip()
    if not texto:
        return None
    sem_acento = "".join(
        ch for ch in unicodedata.normalize("NFKD", texto) if not unicodedata.combining(ch)
    ).lower()
    return CATEGORIAS_ALERTA_RELEVANTES.get(sem_acento)


def _valor_valido_por_metrica(row) -> bool:
    metrica = row["metrica"]
    valor = row["valor"]

    if pd.isna(valor) or not math.isfinite(valor):
        return False

    limites = LIMITES_VALIDOS_METRICA.get(metrica)
    if limites is None:
        return True

    minimo, maximo = limites
    if minimo is not None and valor < minimo:
        return False
    if maximo is not None and valor > maximo:
        return False
    return True


def _consolidar_duplicidade_registro(df: pd.DataFrame) -> pd.DataFrame:
    """
    Garante que cada registro de monitoramento (id_registro) apareça no máximo uma vez,
    preservando a categoria de alerta mais severa (Crítico > Moderado > sem alerta).
    """
    if df.empty or "id_registro" not in df.columns:
        return df

    com_id = df[df["id_registro"].notna()].copy()
    sem_id = df[df["id_registro"].isna()].copy()
    if com_id.empty:
        return df

    prioridade = {"Crítico": 2, "Moderado": 1}
    com_id["_prioridade_alerta"] = com_id["categoria_alerta"].map(prioridade).fillna(0)
    com_id = (
        com_id.sort_values(["id_registro", "_prioridade_alerta"], ascending=[True, False])
        .drop_duplicates(subset=["id_registro"], keep="first")
        .drop(columns=["_prioridade_alerta"])
    )

    if sem_id.empty:
        return com_id
    return pd.concat([com_id, sem_id], ignore_index=True)


def estruturar_e_validar_dados(df_bruto: pd.DataFrame) -> tuple[pd.DataFrame, int]:
    """Padroniza tipos no DataFrame, evita duplicidade por registro e mantém apenas válidos."""
    if df_bruto.empty:
        df_vazio = pd.DataFrame(columns=COLUNAS_CONSULTA + ["possui_alerta"])
        return df_vazio, 0

    df = df_bruto.copy()
    for col in ("id_alerta", "categoria_alerta", "descricao_alerta"):
        if col not in df.columns:
            df[col] = None

    df["categoria_alerta"] = df["categoria_alerta"].apply(_normalizar_categoria_alerta)
    df = _consolidar_duplicidade_registro(df)
    total_bruto = len(df)

    df["id_servidor"] = pd.to_numeric(df["id_servidor"], errors="coerce")
    df["valor"] = pd.to_numeric(df["valor"], errors="coerce")
    df["dt_hora"] = pd.to_datetime(df["dt_hora"], errors="coerce")

    df = df.dropna(subset=["id_servidor", "metrica", "valor", "dt_hora"]).copy()
    df["id_servidor"] = df["id_servidor"].astype(int)
    df["metrica"] = df["metrica"].astype(str).str.strip()
    df["possui_alerta"] = df["categoria_alerta"].notna()

    # Validação vetorizada de limites por métrica (evita df.apply linha a linha)
    mascara_validos = df["valor"].notna() & ~df["valor"].isin([float("inf"), float("-inf")])
    for nome_metrica, (minimo, maximo) in LIMITES_VALIDOS_METRICA.items():
        eh_metrica = df["metrica"] == nome_metrica
        if minimo is not None:
            mascara_validos &= (~eh_metrica) | (df["valor"] >= minimo)
        if maximo is not None:
            mascara_validos &= (~eh_metrica) | (df["valor"] <= maximo)

    df_validos = df[mascara_validos].copy()
    df_validos = df_validos.sort_values(["id_servidor", "dt_hora"]).reset_index(drop=True)

    registros_descartados = total_bruto - len(df_validos)
    return df_validos, registros_descartados


def filtrar_registros_alerta(df_validos: pd.DataFrame) -> pd.DataFrame:
    """
    Etapa separada que filtra exclusivamente registros válidos com alerta
    Moderado ou Crítico identificados via LEFT JOIN.
    """
    if df_validos.empty:
        return df_validos.copy()

    return (
        df_validos[df_validos["categoria_alerta"].isin(["Moderado", "Crítico"])]
        .copy()
        .sort_values(["id_servidor", "dt_hora"])
        .reset_index(drop=True)
    )

def filtrar_alertas_recentes(
    df_alertas: pd.DataFrame,
    minutos: int = 30,
    agora: pd.Timestamp | None = None,
) -> pd.DataFrame:
    """
    Retorna somente os alertas Moderados e Críticos registrados
    nos últimos N minutos.
    """
    if df_alertas.empty:
        return df_alertas.copy()

    if agora is None:
        agora = pd.Timestamp.now()

    inicio = agora - pd.Timedelta(minutes=minutos)

    recentes = df_alertas[
        (df_alertas["dt_hora"] >= inicio)
        & (df_alertas["dt_hora"] <= agora)
    ].copy()

    return recentes.sort_values(
        ["dt_hora", "id_servidor"]
    ).reset_index(drop=True)

def identificar_correlacoes_relevantes(
    resultados_historicos: list[ResultadoCorrelacao],
    df_alertas_recentes: pd.DataFrame,
) -> list[dict]:
    """
    Retorna somente os pares em que as duas métricas
    apresentaram alertas nos últimos 30 minutos.

    A correlação apresentada é sempre a calculada
    com o histórico completo disponível.
    """

    correlacoes_relevantes = []

    if df_alertas_recentes.empty:
        return correlacoes_relevantes

    for resultado in resultados_historicos:

        # Condição 2: o par precisa possuir correlação histórica válida calculada
        if not resultado.diagnostico_valido:
            continue

        # Busca os alertas recentes da primeira métrica.
        alertas_x = df_alertas_recentes[
            df_alertas_recentes["metrica"] == resultado.metrica_x
        ]

        # Busca os alertas recentes da segunda métrica.
        alertas_y = df_alertas_recentes[
            df_alertas_recentes["metrica"] == resultado.metrica_y
        ]

        # Condição 1: só considera o par se as duas métricas
        # apresentaram alertas recentes nos últimos 30 minutos.
        if alertas_x.empty or alertas_y.empty:
            continue

        item = asdict(resultado)

        item["alertas_recentes"] = {
            "metrica_x": {
                "total": len(alertas_x),
                "criticos": int(
                    (alertas_x["categoria_alerta"] == "Crítico").sum()
                ),
                "moderados": int(
                    (alertas_x["categoria_alerta"] == "Moderado").sum()
                ),
                "ultimo_alerta": alertas_x["dt_hora"].max(),
                "registros": [
                    {
                        "valor": float(row["valor"]) if pd.notna(row["valor"]) else None,
                        "categoria": str(row["categoria_alerta"]) if pd.notna(row["categoria_alerta"]) else None,
                        "dt_hora": row["dt_hora"]
                    }
                    for _, row in alertas_x.iterrows()
                ]
            },
            "metrica_y": {
                "total": len(alertas_y),
                "criticos": int(
                    (alertas_y["categoria_alerta"] == "Crítico").sum()
                ),
                "moderados": int(
                    (alertas_y["categoria_alerta"] == "Moderado").sum()
                ),
                "ultimo_alerta": alertas_y["dt_hora"].max(),
                "registros": [
                    {
                        "valor": float(row["valor"]) if pd.notna(row["valor"]) else None,
                        "categoria": str(row["categoria_alerta"]) if pd.notna(row["categoria_alerta"]) else None,
                        "dt_hora": row["dt_hora"]
                    }
                    for _, row in alertas_y.iterrows()
                ]
            },
        }

        item["o_que_foi_identificado"] = (
            "As duas métricas apresentaram alertas nos últimos 30 minutos "
            "e possuem uma associação histórica."
        )

        item["possivel_interpretacao"] = resultado.interpretacao

        correlacoes_relevantes.append(item)

    return correlacoes_relevantes

def _serie_metrica_agregada(df_servidor: pd.DataFrame, nome_metrica: str) -> pd.DataFrame:
    sub = df_servidor[df_servidor["metrica"] == nome_metrica][["dt_hora", "valor"]].copy()
    if sub.empty:
        return sub

    # Agrega múltiplas leituras no mesmo timestamp exato para evitar duplicidade no pareamento
    return (
        sub.groupby("dt_hora", as_index=False)["valor"]
        .mean()
        .sort_values("dt_hora")
        .reset_index(drop=True)
    )


def parear_por_tempo_compativel(
    serie_x: pd.DataFrame,
    serie_y: pd.DataFrame,
    tolerancia: pd.Timedelta = TOLERANCIA_TEMPO,
) -> pd.DataFrame:
    """
    Pareia medições de duas métricas do mesmo servidor garantindo compatibilidade temporal.
    Cada leitura é pareada no máximo uma vez com a leitura mais próxima dentro da tolerância.
    """
    colunas_saida = ["dt_hora_x", "dt_hora_y", "valor_x", "valor_y", "diferenca_tempo"]
    if serie_x.empty or serie_y.empty:
        return pd.DataFrame(columns=colunas_saida)

    esquerda = serie_x.rename(columns={"dt_hora": "dt_hora_x", "valor": "valor_x"}).copy()
    direita = serie_y.rename(columns={"dt_hora": "dt_hora_y", "valor": "valor_y"}).copy()

    pareados = pd.merge_asof(
        esquerda.sort_values("dt_hora_x"),
        direita.sort_values("dt_hora_y"),
        left_on="dt_hora_x",
        right_on="dt_hora_y",
        direction="nearest",
        tolerance=tolerancia,
    )

    pareados = pareados.dropna(subset=["dt_hora_y", "valor_x", "valor_y"]).copy()
    if pareados.empty:
        return pd.DataFrame(columns=colunas_saida)

    pareados["diferenca_tempo"] = (pareados["dt_hora_x"] - pareados["dt_hora_y"]).abs()
    pareados = (
        pareados.sort_values("diferenca_tempo")
        .drop_duplicates(subset=["dt_hora_y"], keep="first")
        .drop_duplicates(subset=["dt_hora_x"], keep="first")
        .sort_values("dt_hora_x")
        .reset_index(drop=True)
    )

    return pareados[colunas_saida]


def classificar_correlacao(r: float) -> tuple[str, str]:
    """Classifica direção e intensidade do coeficiente de correlação de Pearson."""
    modulo = abs(r)

    if modulo < 0.10:
        return "Próxima de zero", "Nula / Muito fraca"

    direcao = "Positiva" if r > 0 else "Negativa"

    if modulo < 0.30:
        intensidade = "Fraca"
    elif modulo < 0.70:
        intensidade = "Moderada"
    elif modulo < 0.90:
        intensidade = "Forte"
    else:
        intensidade = "Muito forte"

    return direcao, intensidade


def gerar_interpretacao(chave: str, r: float, direcao: str, intensidade: str) -> str:
    """Gera interpretação descritiva sem inferir causalidade."""
    modulo = abs(r)

    if modulo < 0.10:
        return (
            "Não foi observada associação linear relevante entre as métricas no período compatível "
            "(comportamento próximo de zero). Correlação não implica causalidade."
        )

    if chave == "cpu_temp":
        if r > 0:
            return (
                f"Associação {direcao.lower()} {intensidade.lower()}: períodos com maior uso de CPU "
                "tendem a coincidir com temperaturas mais elevadas, sugerindo possível aquecimento sob carga "
                "(indício a investigar junto ao resfriamento; correlação não comprova causalidade)."
            )
        return (
            f"Associação {direcao.lower()} {intensidade.lower()}: maiores usos de CPU coincidiram com "
            "temperaturas menores no recorte analisado, o que pode refletir variações externas ou atuação térmica "
            "(correlação não comprova causalidade)."
        )

    if chave == "cpu_ram":
        if r > 0:
            return (
                f"Associação {direcao.lower()} {intensidade.lower()}: aumentos no uso de CPU costumam ocorrer "
                "em conjunto com maior consumo de memória RAM, indicando possível pressão simultânea de carga "
                "(correlação não comprova causalidade)."
            )
        return (
            f"Associação {direcao.lower()} {intensidade.lower()}: uso de CPU e uso de RAM variaram em sentidos "
            "opostos no período, podendo indicar alternância de processos ou gargalos distintos "
            "(correlação não comprova causalidade)."
        )

    if chave == "cpu_latencia":
        if r > 0:
            return (
                f"Associação {direcao.lower()} {intensidade.lower()}: maior uso de CPU coincidiu com aumento "
                "da latência de rede, apontando possível contenção simultânea no processamento ou tráfego dos pórticos "
                "(correlação não comprova causalidade)."
            )
        return (
            f"Associação {direcao.lower()} {intensidade.lower()}: menor uso de CPU coincidiu com maior latência, "
            "sugerindo que eventuais picos de latência podem estar associados a fatores externos à CPU "
            "(correlação não comprova causalidade)."
        )

    if chave == "disco":
        if r < 0:
            return (
                f"Associação {direcao.lower()} {intensidade.lower()}: comportamento esperado e consistente, "
                "pois o aumento do espaço utilizado acompanha a redução do espaço disponível "
                "(correlação não comprova causalidade)."
            )
        return (
            f"Associação {direcao.lower()} {intensidade.lower()}: comportamento atípico para métricas de disco "
            "complementares; recomenda-se verificar a integridade das coletas no período "
            "(correlação não comprova causalidade)."
        )

    return (
        f"Associação {direcao.lower()} {intensidade.lower()} observada entre as métricas no período analisado "
        "(correlação não comprova causalidade)."
    )


def analisar_par_servidor(
    df_servidor: pd.DataFrame,
    titulo: str,
    metrica_x: str,
    metrica_y: str,
    chave: str,
    tolerancia: pd.Timedelta = TOLERANCIA_TEMPO,
    min_pares: int = MIN_PARES_CONFIABILIDADE,
) -> ResultadoCorrelacao:
    serie_x = _serie_metrica_agregada(df_servidor, metrica_x)
    serie_y = _serie_metrica_agregada(df_servidor, metrica_y)
    qtd_x = len(serie_x)
    qtd_y = len(serie_y)

    if qtd_x == 0 or qtd_y == 0:
        faltantes = []
        if qtd_x == 0:
            faltantes.append(metrica_x)
        if qtd_y == 0:
            faltantes.append(metrica_y)
        return ResultadoCorrelacao(
            titulo=titulo,
            metrica_x=metrica_x,
            metrica_y=metrica_y,
            chave=chave,
            qtd_x_validos=qtd_x,
            qtd_y_validos=qtd_y,
            qtd_pares=0,
            qtd_descartados_tempo=max(qtd_x, qtd_y),
            inicio_periodo=None,
            fim_periodo=None,
            correlacao=None,
            direcao=None,
            intensidade=None,
            media_x=None,
            media_y=None,
            interpretacao="",
            diagnostico_valido=False,
            motivo_indisponibilidade=f"Sem registros válidos para: {', '.join(faltantes)}.",
        )

    pares = parear_por_tempo_compativel(serie_x, serie_y, tolerancia=tolerancia)
    qtd_pares = len(pares)
    qtd_descartados_tempo = (qtd_x - qtd_pares) + (qtd_y - qtd_pares)

    if qtd_pares == 0:
        return ResultadoCorrelacao(
            titulo=titulo,
            metrica_x=metrica_x,
            metrica_y=metrica_y,
            chave=chave,
            qtd_x_validos=qtd_x,
            qtd_y_validos=qtd_y,
            qtd_pares=0,
            qtd_descartados_tempo=qtd_descartados_tempo,
            inicio_periodo=None,
            fim_periodo=None,
            correlacao=None,
            direcao=None,
            intensidade=None,
            media_x=None,
            media_y=None,
            interpretacao="",
            diagnostico_valido=False,
            motivo_indisponibilidade=(
                f"Não há registros em períodos compatíveis (tolerância de {int(tolerancia.total_seconds())}s)."
            ),
        )

    inicio_periodo = min(pares["dt_hora_x"].min(), pares["dt_hora_y"].min())
    fim_periodo = max(pares["dt_hora_x"].max(), pares["dt_hora_y"].max())

    if qtd_pares < min_pares:
        return ResultadoCorrelacao(
            titulo=titulo,
            metrica_x=metrica_x,
            metrica_y=metrica_y,
            chave=chave,
            qtd_x_validos=qtd_x,
            qtd_y_validos=qtd_y,
            qtd_pares=qtd_pares,
            qtd_descartados_tempo=qtd_descartados_tempo,
            inicio_periodo=inicio_periodo,
            fim_periodo=fim_periodo,
            correlacao=None,
            direcao=None,
            intensidade=None,
            media_x=float(pares["valor_x"].mean()),
            media_y=float(pares["valor_y"].mean()),
            interpretacao="",
            diagnostico_valido=False,
            motivo_indisponibilidade=(
                f"Dados insuficientes para análise confiável ({qtd_pares} pares compatíveis; "
                f"mínimo exigido: {min_pares})."
            ),
        )

    if pares["valor_x"].nunique() <= 1 or pares["valor_y"].nunique() <= 1:
        return ResultadoCorrelacao(
            titulo=titulo,
            metrica_x=metrica_x,
            metrica_y=metrica_y,
            chave=chave,
            qtd_x_validos=qtd_x,
            qtd_y_validos=qtd_y,
            qtd_pares=qtd_pares,
            qtd_descartados_tempo=qtd_descartados_tempo,
            inicio_periodo=inicio_periodo,
            fim_periodo=fim_periodo,
            correlacao=None,
            direcao=None,
            intensidade=None,
            media_x=float(pares["valor_x"].mean()),
            media_y=float(pares["valor_y"].mean()),
            interpretacao="",
            diagnostico_valido=False,
            motivo_indisponibilidade=(
                "Variabilidade nula em uma ou ambas as métricas no período compatível; "
                "não é possível calcular correlação confiável."
            ),
        )

    r = float(pares["valor_x"].corr(pares["valor_y"], method="pearson"))
    if pd.isna(r) or not math.isfinite(r):
        return ResultadoCorrelacao(
            titulo=titulo,
            metrica_x=metrica_x,
            metrica_y=metrica_y,
            chave=chave,
            qtd_x_validos=qtd_x,
            qtd_y_validos=qtd_y,
            qtd_pares=qtd_pares,
            qtd_descartados_tempo=qtd_descartados_tempo,
            inicio_periodo=inicio_periodo,
            fim_periodo=fim_periodo,
            correlacao=None,
            direcao=None,
            intensidade=None,
            media_x=float(pares["valor_x"].mean()),
            media_y=float(pares["valor_y"].mean()),
            interpretacao="",
            diagnostico_valido=False,
            motivo_indisponibilidade="Não foi possível calcular um coeficiente de correlação válido.",
        )

    direcao, intensidade = classificar_correlacao(r)
    interpretacao = gerar_interpretacao(chave, r, direcao, intensidade)

    return ResultadoCorrelacao(
        titulo=titulo,
        metrica_x=metrica_x,
        metrica_y=metrica_y,
        chave=chave,
        qtd_x_validos=qtd_x,
        qtd_y_validos=qtd_y,
        qtd_pares=qtd_pares,
        qtd_descartados_tempo=qtd_descartados_tempo,
        inicio_periodo=inicio_periodo,
        fim_periodo=fim_periodo,
        correlacao=r,
        direcao=direcao,
        intensidade=intensidade,
        media_x=float(pares["valor_x"].mean()),
        media_y=float(pares["valor_y"].mean()),
        interpretacao=interpretacao,
        diagnostico_valido=True,
    )


def analisar_alertas_servidor(
    df_alertas_srv: pd.DataFrame,
    tolerancia: pd.Timedelta = TOLERANCIA_TEMPO,
    min_pares_pearson: int = MIN_PARES_CONFIABILIDADE,
) -> ResumoAlertasServidor:
    """
    Analisa exclusivamente registros com alerta Moderado ou Crítico de um servidor:
    - Resume severidade e métricas afetadas (quantidade, média e máximo);
    - Calcula correlação de Pearson complementar apenas no recorte em alerta quando houver pares suficientes.
    """
    if df_alertas_srv.empty:
        return ResumoAlertasServidor(
            total_registros_alerta=0,
            qtd_criticos=0,
            qtd_moderados=0,
            por_metrica=[],
            correlacoes_em_alerta=[],
        )

    qtd_criticos = int((df_alertas_srv["categoria_alerta"] == "Crítico").sum())
    qtd_moderados = int((df_alertas_srv["categoria_alerta"] == "Moderado").sum())

    resumo_metricas = []
    for metrica, grupo in df_alertas_srv.groupby("metrica"):
        resumo_metricas.append(
            {
                "metrica": metrica,
                "total": len(grupo),
                "criticos": int((grupo["categoria_alerta"] == "Crítico").sum()),
                "moderados": int((grupo["categoria_alerta"] == "Moderado").sum()),
                "media": float(grupo["valor"].mean()),
                "maximo": float(grupo["valor"].max()),
            }
        )
    resumo_metricas.sort(key=lambda x: (-x["criticos"], -x["total"], x["metrica"]))

    df_alertas_unicos = df_alertas_srv.drop_duplicates(subset=["id_registro"]).copy()
    correlacoes_alerta = []
    for titulo, metrica_x, metrica_y, chave in PARES_METRICAS:
        res_alerta = analisar_par_servidor(
            df_alertas_unicos,
            titulo=titulo,
            metrica_x=metrica_x,
            metrica_y=metrica_y,
            chave=chave,
            tolerancia=tolerancia,
            min_pares=min_pares_pearson,
        )
        if res_alerta.qtd_pares > 0:
            correlacoes_alerta.append(res_alerta)

    return ResumoAlertasServidor(
        total_registros_alerta=len(df_alertas_srv),
        qtd_criticos=qtd_criticos,
        qtd_moderados=qtd_moderados,
        por_metrica=resumo_metricas,
        correlacoes_em_alerta=correlacoes_alerta,
    )


def analisar_servidores(
    df_servidores: pd.DataFrame,
    df_validos: pd.DataFrame,
    df_alertas: pd.DataFrame | None = None,
    tolerancia: pd.Timedelta = TOLERANCIA_TEMPO,
    min_pares: int = MIN_PARES_CONFIABILIDADE,
) -> list[dict]:
    """
    Executa isoladamente para cada servidor:
    1) Análise estatística de Pearson no histórico geral válido;
    2) Análise destacada dos registros com alertas Moderados e Críticos.
    """
    if df_alertas is None:
        df_alertas = filtrar_registros_alerta(df_validos)

    servidores_mapa = {}

    if not df_servidores.empty:
        for _, row in df_servidores.iterrows():
            sid = int(row["id_servidor"])
            servidores_mapa[sid] = {
                "id_servidor": sid,
                "tipo_servidor": row.get("tipo_servidor") or "Não informado",
                "ip_servidor": row.get("ip_servidor") or "Não informado",
            }

    if not df_validos.empty:
        for sid, grupo in df_validos.groupby("id_servidor"):
            sid_int = int(sid)
            if sid_int not in servidores_mapa:
                servidores_mapa[sid_int] = {
                    "id_servidor": sid_int,
                    "tipo_servidor": grupo["tipo_servidor"].iloc[0] or "Não informado",
                    "ip_servidor": grupo["ip_servidor"].iloc[0] or "Não informado",
                }

    relatorios = []
    for sid in sorted(servidores_mapa):
        info = servidores_mapa[sid]
        df_srv = (
            df_validos[df_validos["id_servidor"] == sid].drop_duplicates(subset=["id_registro"]).copy()
            if not df_validos.empty
            else pd.DataFrame(columns=COLUNAS_CONSULTA + ["possui_alerta"])
        )
        df_srv_alertas = (
            df_alertas[df_alertas["id_servidor"] == sid].copy()
            if not df_alertas.empty
            else pd.DataFrame(columns=COLUNAS_CONSULTA + ["possui_alerta"])
        )

        resultados_pares = [
            analisar_par_servidor(
                df_srv,
                titulo=titulo,
                metrica_x=metrica_x,
                metrica_y=metrica_y,
                chave=chave,
                tolerancia=tolerancia,
                min_pares=min_pares,
            )
            for titulo, metrica_x, metrica_y, chave in PARES_METRICAS
        ]

        resumo_alertas = analisar_alertas_servidor(
            df_srv_alertas,
            tolerancia=tolerancia,
            min_pares_pearson=min_pares,
        )

        relatorios.append(
            {
                **info,
                "qtd_registros_validos": len(df_srv),
                "qtd_registros_com_alerta": int(df_srv["possui_alerta"].sum()) if not df_srv.empty else 0,
                "inicio_geral": df_srv["dt_hora"].min() if not df_srv.empty else None,
                "fim_geral": df_srv["dt_hora"].max() if not df_srv.empty else None,
                "resultados": resultados_pares,
                "resumo_alertas": resumo_alertas,
            }
        )

    return relatorios

def converter_para_json(valor):
    """Converte tipos utilizados pelo pandas para tipos aceitos pelo JSON."""

    if isinstance(valor, pd.Timestamp):
        return valor.isoformat(sep=" ")

    if pd.isna(valor):
        return None

    if hasattr(valor, "item"):
        return valor.item()

    raise TypeError(f"Tipo não serializável: {type(valor)}")


def gerar_payload_json(
    relatorio: dict,
    df_alertas_recentes: pd.DataFrame,
    minutos: int = 30,
) -> dict:
    """
    Organiza somente as correlações históricas
    que possuem alertas recentes nas duas métricas,
    além de fornecer os resultados completos para o frontend.
    """

    correlacoes_relevantes = identificar_correlacoes_relevantes(
        resultados_historicos=relatorio["resultados"],
        df_alertas_recentes=df_alertas_recentes,
    )

    resultados_serializaveis = []
    for r in relatorio.get("resultados", []):
        if hasattr(r, "__dataclass_fields__"):
            resultados_serializaveis.append(asdict(r))
        else:
            resultados_serializaveis.append(r)

    resumo_alertas_dict = None
    if "resumo_alertas" in relatorio and relatorio["resumo_alertas"] is not None:
        al = relatorio["resumo_alertas"]
        resumo_alertas_dict = {
            "total_registros_alerta": getattr(al, "total_registros_alerta", 0),
            "qtd_criticos": getattr(al, "qtd_criticos", 0),
            "qtd_moderados": getattr(al, "qtd_moderados", 0),
            "por_metrica": getattr(al, "por_metrica", []),
        }

    return {
        "sucesso": True,

        "servidor": {
            "id_servidor": relatorio["id_servidor"],
            "tipo_servidor": relatorio["tipo_servidor"],
            "ip_servidor": relatorio["ip_servidor"],
        },

        "janela_alertas_minutos": minutos,

        "total_correlacoes_relevantes": len(correlacoes_relevantes),

        "correlacoes_relevantes": correlacoes_relevantes,

        "resultados_historicos": resultados_serializaveis,

        "resumo_alertas": resumo_alertas_dict,
    }

def exibir_relatorio(
    relatorios: list[dict],
    total_bruto: int,
    registros_descartados: int,
    total_validos: int,
    total_alertas_relevantes: int = 0,
) -> None:
    largura = 78
    print("=" * largura)
    print("DIAGNÓSTICO ESTATÍSTICO DE SERVIDORES - SORVESYS")
    print("=" * largura)
    print(f"Registros consultados no MySQL       : {total_bruto}")
    print(f"Registros inválidos descartados      : {registros_descartados}")
    print(f"Registros válidos analisados         : {total_validos}")
    print(f"Alertas Moderados/Críticos filtrados : {total_alertas_relevantes}")
    print(f"Servidores avaliados                 : {len(relatorios)}")
    print(
        f"Critérios Pearson                    : mínimo de {MIN_PARES_CONFIABILIDADE} pares "
        f"e janela temporal <= {int(TOLERANCIA_TEMPO.total_seconds())}s"
    )
    print(
        "Aviso metodológico                   : correlação indica associação estatística "
        "e não comprova relação de causa e efeito."
    )

    if not relatorios:
        print("\nNenhum servidor encontrado para análise.")
        print("=" * largura)
        return

    for srv in relatorios:
        print("\n" + "-" * largura)
        print(
            f"SERVIDOR ID {srv['id_servidor']} | Tipo: {srv['tipo_servidor']} | IP: {srv['ip_servidor']}"
        )

        if srv["qtd_registros_validos"] == 0:
            print("Registros válidos: 0")
            print(
                "Status: Diagnóstico não gerado por ausência de registros válidos para este servidor."
            )
            continue

        print(
            f"Registros válidos: {srv['qtd_registros_validos']} "
            f"(com alerta Moderado/Crítico: {srv['qtd_registros_com_alerta']}) | "
            f"Período: {srv['inicio_geral']:%Y-%m-%d %H:%M:%S} até {srv['fim_geral']:%Y-%m-%d %H:%M:%S}"
        )

        print("\n  [1] ANÁLISE ESTATÍSTICA DO HISTÓRICO GERAL (CORRELAÇÃO DE PEARSON)")
        for res in srv["resultados"]:
            print(f"\n    • {res.titulo}")
            print(f"      Métricas: {res.metrica_x} vs {res.metrica_y}")
            print(
                f"      Amostras válidas: {res.qtd_x_validos} / {res.qtd_y_validos} | "
                f"Pares compatíveis no tempo: {res.qtd_pares}"
            )

            if res.inicio_periodo is not None and res.fim_periodo is not None:
                print(
                    f"      Período compatível: {res.inicio_periodo:%Y-%m-%d %H:%M:%S} "
                    f"até {res.fim_periodo:%Y-%m-%d %H:%M:%S}"
                )

            if not res.diagnostico_valido:
                print(f"      Diagnóstico: Não gerado - {res.motivo_indisponibilidade}")
                continue

            print(
                f"      Médias no período: {res.metrica_x} = {res.media_x:.2f} | "
                f"{res.metrica_y} = {res.media_y:.2f}"
            )
            print(
                f"      Correlação (Pearson r): {res.correlacao:+.4f} | "
                f"Direção: {res.direcao} | Intensidade: {res.intensidade}"
            )
            print(f"      Interpretação: {res.interpretacao}")

        print("\n  [2] ANÁLISE DESTACADA DE ALERTAS (MODERADOS E CRÍTICOS)")
        al = srv["resumo_alertas"]
        if al.total_registros_alerta == 0:
            print("    Nenhum alerta Moderado ou Crítico registrado para este servidor.")
            continue

        print(
            f"    Total de medições em alerta: {al.total_registros_alerta} "
            f"(Críticos: {al.qtd_criticos} | Moderados: {al.qtd_moderados})"
        )
        for item in al.por_metrica:
            print(
                f"    - {item['metrica']}: {item['total']} alerta(s) "
                f"[Crítico: {item['criticos']}, Moderado: {item['moderados']}] | "
                f"Média: {item['media']:.2f} | Pico: {item['maximo']:.2f}"
            )

        if al.correlacoes_em_alerta:
            print("\n    Correlação de Pearson no recorte exclusivo de alertas:")
            for res_a in al.correlacoes_em_alerta:
                if res_a.diagnostico_valido:
                    print(
                        f"    • {res_a.titulo} ({res_a.qtd_pares} pares em alerta): "
                        f"r = {res_a.correlacao:+.4f} ({res_a.direcao}, {res_a.intensidade})"
                    )
                else:
                    print(
                        f"    • {res_a.titulo} ({res_a.qtd_pares} pares em alerta): "
                        f"Pearson não gerado - {res_a.motivo_indisponibilidade}"
                    )

    print("\n" + "=" * largura)



def main() -> None:
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--json",
        action="store_true",
        help="Retorna os resultados em formato JSON."
    )

    parser.add_argument(
        "--servidor-id",
        type=int,
        help="ID do servidor que será analisado."
    )

    parser.add_argument(
        "--servidor-ids",
        type=str,
        help="Lista de IDs de servidores separados por vírgula (ex.: 1,2,5)."
    )

    args = parser.parse_args()

    ids_alvo = None
    if args.servidor_id is not None:
        ids_alvo = [args.servidor_id]
    elif args.servidor_ids:
        ids_alvo = [
            int(parte.strip())
            for parte in args.servidor_ids.split(",")
            if parte.strip().isdigit()
        ]

    conexao = None

    try:
        conexao = conectar_banco()

        if conexao.is_connected() and not args.json:
            print("Conexão com o banco realizada com sucesso!\n")

        df_servidores, df_bruto = consultar_dados(conexao, servidor_ids=ids_alvo)

        df_validos, registros_descartados = estruturar_e_validar_dados(
            df_bruto
        )

        df_alertas = filtrar_registros_alerta(df_validos)

        # MODO JSON: INTEGRAÇÃO COM O NODE.JS
        if args.json:

            # Se não especificou servidor_id, gera payload para todos os servidores cadastrados
            if args.servidor_id is None:
                lista_payloads = []
                for sid in sorted(df_servidores["id_servidor"].unique()):
                    sid_int = int(sid)
                    df_s = df_servidores[df_servidores["id_servidor"] == sid_int].copy()
                    df_v = df_validos[df_validos["id_servidor"] == sid_int].copy()
                    df_a = df_alertas[df_alertas["id_servidor"] == sid_int].copy()

                    agora_s = pd.Timestamp.now()
                    df_ar = filtrar_alertas_recentes(df_a, minutos=30, agora=agora_s)

                    rels = analisar_servidores(df_s, df_v, df_ar)
                    if rels:
                        p = gerar_payload_json(
                            relatorio=rels[0],
                            df_alertas_recentes=df_ar,
                            minutos=30
                        )
                        p["gerado_em"] = agora_s
                        lista_payloads.append(p)

                print(json.dumps({
                    "sucesso": True,
                    "servidores": lista_payloads
                }, ensure_ascii=False, indent=2, default=converter_para_json, allow_nan=False))
                return

            id_servidor = args.servidor_id

            df_servidor = df_servidores[
                df_servidores["id_servidor"] == id_servidor
            ].copy()

            if df_servidor.empty:
                print(json.dumps({
                    "sucesso": False,
                    "erro": f"Servidor com ID {id_servidor} não encontrado."
                }, ensure_ascii=False))
                return

            # Mantém todas as medições válidas do histórico do servidor.
            df_validos_servidor = df_validos[
                df_validos["id_servidor"] == id_servidor
            ].copy()

            # Separa os alertas do servidor.
            df_alertas_servidor = df_alertas[
                df_alertas["id_servidor"] == id_servidor
            ].copy()

            agora = pd.Timestamp.now()

            # Filtra somente alertas dos últimos 30 minutos.
            df_alertas_recentes = filtrar_alertas_recentes(
                df_alertas_servidor,
                minutos=30,
                agora=agora
            )

            # Calcula Pearson com o histórico completo.
            # Utiliza alertas recentes somente para o resumo de alertas.
            relatorios = analisar_servidores(
                df_servidor,
                df_validos_servidor,
                df_alertas_recentes
            )

            relatorio = relatorios[0]

            # Monta o JSON com as correlações históricas
            # que possuem alertas recentes nas duas métricas.
            payload = gerar_payload_json(
                relatorio=relatorio,
                df_alertas_recentes=df_alertas_recentes,
                minutos=30
            )

            payload["gerado_em"] = agora

            print(json.dumps(
                payload,
                ensure_ascii=False,
                indent=2,
                default=converter_para_json,
                allow_nan=False
            ))

            return

        # MODO TERMINAL: MANTÉM A ANÁLISE ORIGINAL
        relatorios = analisar_servidores(
            df_servidores,
            df_validos,
            df_alertas
        )

        exibir_relatorio(
            relatorios=relatorios,
            total_bruto=len(df_validos) + registros_descartados,
            registros_descartados=registros_descartados,
            total_validos=len(df_validos),
            total_alertas_relevantes=len(df_alertas),
        )

    except mysql.connector.Error as erro:

        if args.json:
            print(json.dumps({
                "sucesso": False,
                "erro": f"Erro ao acessar o banco MySQL: {erro}"
            }, ensure_ascii=False))
        else:
            print(f"Erro ao acessar o banco MySQL: {erro}")

    except Exception as erro:

        if args.json:
            print(json.dumps({
                "sucesso": False,
                "erro": str(erro)
            }, ensure_ascii=False))
        else:
            raise

    finally:
        if conexao is not None and conexao.is_connected():
            conexao.close()


if __name__ == "__main__":
    main()

