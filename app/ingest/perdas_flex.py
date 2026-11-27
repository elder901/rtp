"""Perdas de estoque do ERP Flex por produto, para anular o crédito das mercadorias perdidas (engine/perdas.py).

Perecimento, deterioração, roubo, furto ou extravio anulam o crédito da compra: na reforma, o cClassTrib 620007 da
calculadora oficial ("Anulação" do crédito da operação antecedente); hoje, o estorno de ICMS e de PIS/COFINS. No
Flex (movprodd_part, status N) a perda aparece como:
- EPE: emissão de perdas (descarte, perdas de produção, trocas inutilizadas);
- EFE − ESE: faltas menos sobras de estoque (inventário), no total da empresa (perdido_por_produto);
- EOS 7602/7607: "Perdas - Produtos" e "Perdas - Trocas" lançadas como outras saídas.
Consumo interno (ECI) não é perda: é matéria-prima da produção ou uso da loja, que mantém o crédito.
As compras (EAQ) do mesmo produto dão a base da taxa de perda. Valores a custo, como o ERP grava.
"""
from __future__ import annotations

import gzip
import json
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path

from app.ingest.cadastro_flex import so_digitos

DOCUMENTOS_PERDA_OUTRAS_SAIDAS = ("7602", "7607")
CONSULTA = """SELECT m.mprd_prod_codigo AS cod,
 round(coalesce(sum(m.mprd_valor) FILTER (WHERE m.mprd_dcto_tipo = 'EAQ'), 0), 2) AS compras,
 round(coalesce(sum(m.mprd_valor) FILTER (WHERE m.mprd_dcto_tipo = 'EPE'
                                     OR m.mprd_dcto_codigo IN ('7602', '7607')), 0), 2) AS perdas,
 round(coalesce(sum(m.mprd_valor) FILTER (WHERE m.mprd_dcto_tipo = 'EFE'), 0), 2) AS faltas,
 round(coalesce(sum(m.mprd_valor) FILTER (WHERE m.mprd_dcto_tipo = 'ESE'), 0), 2) AS sobras
FROM movprodd_part m
WHERE m.mprd_datamvto BETWEEN '{inicio}' AND '{fim}' AND m.mprd_status = 'N'
  AND m.mprd_dcto_tipo IN ('EAQ', 'EPE', 'EFE', 'ESE', 'EOS')
GROUP BY 1
HAVING coalesce(sum(m.mprd_valor) FILTER (WHERE m.mprd_dcto_tipo IN ('EPE', 'EFE', 'ESE')
                                          OR m.mprd_dcto_codigo IN ('7602', '7607')), 0) > 0
ORDER BY 1"""


@dataclass
class PerdaProduto:
    codigo: str
    compras: Decimal
    perdas: Decimal
    faltas: Decimal
    sobras: Decimal

    @property
    def falta_liquida(self) -> Decimal:
        return max(self.faltas - self.sobras, Decimal(0))


def perdido_por_produto(perdas: list[PerdaProduto]) -> dict[str, Decimal]:
    """Perdas emitidas + faltas de inventário, por produto. A falta de cada produto é líquida das sobras dele, e o
    conjunto é reduzido na proporção que leva ao total de faltas menos sobras da empresa: sobra de um produto que na
    verdade é falta de outro (contagem trocando códigos) não pode inflar a perda."""
    total_liquido = max(sum((p.faltas - p.sobras for p in perdas), Decimal(0)), Decimal(0))
    soma_por_produto = sum((p.falta_liquida for p in perdas), Decimal(0))
    fator = total_liquido / soma_por_produto if soma_por_produto else Decimal(0)
    return {p.codigo: p.perdas + p.falta_liquida * fator for p in perdas}


def _d(v) -> Decimal:
    return Decimal(str(v)) if v not in (None, "") else Decimal(0)


def montar(linhas: list[dict]) -> list[PerdaProduto]:
    por_codigo: dict[str, PerdaProduto] = {}
    for l in linhas:
        codigo = so_digitos(l["cod"]).lstrip("0") or "0"
        if codigo not in por_codigo:                     # páginas que se sobrepõem não contam duas vezes
            por_codigo[codigo] = PerdaProduto(codigo, _d(l["compras"]), _d(l["perdas"]), _d(l["faltas"]),
                                              _d(l["sobras"]))
    return list(por_codigo.values())


def ler_resultados(arquivos: list[Path]) -> list[PerdaProduto]:
    linhas = []
    for arquivo in arquivos:
        with open(arquivo, encoding="utf-8") as f:
            dados = json.load(f)
        if dados.get("truncated"):
            raise ValueError(f"{Path(arquivo).name}: resultado cortado pelo teto de linhas; consulte em páginas menores.")
        linhas += dados.get("rows") or []
    return montar(linhas)


def ler_do_banco(fonte, inicio: str, fim: str) -> list[PerdaProduto]:
    return montar(fonte.consulta("erp", CONSULTA.format(inicio=inicio, fim=fim)))


def para_json(perdas: list[PerdaProduto]) -> bytes:
    return gzip.compress(json.dumps([asdict(p) for p in perdas], default=str, separators=(",", ":")).encode())


def de_json(dados: bytes) -> list[PerdaProduto]:
    return [PerdaProduto(p["codigo"], *(Decimal(p[k]) for k in ("compras", "perdas", "faltas", "sobras")))
            for p in json.loads(gzip.decompress(dados))]
