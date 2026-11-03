"""Cadastro de produtos e tributação do ERP Flex, para a revisão de cadastro (relatorios/cadastro.py).

No Flex cada produto aponta para um código de tributação (produtos.prod_trib_codigo), que define o ICMS e o
PIS/COFINS de cada movimento (tabela tributacao: uma linha por tipo de movimento, UF de origem e de destino). O código
costuma ser montado a partir do NCM ("19053100-00" = NCM 1905.31.00, variação 00). Da tributação interessa a linha
da venda no PDV (movimento EVP) dentro da UF da empresa. A tabela ncmspiscofins traz o CST de PIS/COFINS de saída
esperado para os NCMs de tratamento especial (alíquota zero, monofásico) — às vezes mais de um por NCM, conforme a
natureza da receita.

Duas fontes, o mesmo resultado: a conexão de leitura com o banco do ERP (RTP_FLEX_ERP_URL) ou os resultados das três
consultas abaixo em JSON ({"rows": [...]}), reconhecidos pelas colunas. Produtos cancelados (status C) ficam de fora.
"""
from __future__ import annotations

import gzip
import json
from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

from app.produto import gtin_global

PRODUTOS = """SELECT prod_codigo AS codigo, prod_descricao AS descricao, prod_codigoncm AS ncm, prod_trib_codigo AS trib,
 prod_trbs_codigo AS trbs, prod_grup_nome AS grupo, prod_status AS status, prod_codbarras AS ean
FROM produtos WHERE coalesce(prod_status, '') <> 'C' ORDER BY prod_codigo"""

TRIBUTACAO = """SELECT trib_codigo AS trib_codigo, trib_descricao AS trib_descricao, trib_simb AS simbolo,
 trib_codnf AS cst_icms, trib_icms AS aliq_icms, trib_redbc AS red_bc, trib_cstpis AS cst_pis,
 trib_cstcofins AS cst_cofins, trib_dtival AS inicio, trib_dtfval AS fim
FROM tributacao WHERE trib_mvtos LIKE '%EVP%' AND trib_uforigem LIKE '%{uf}%' AND trib_ufdestino LIKE '%{uf}%'
ORDER BY trib_codigo"""

NCM_PIS_COFINS = """SELECT ncpc_codigoncm AS ncm_pis, ncpc_natureza AS natureza, ncpc_cstsaida AS cst_saida
FROM ncmspiscofins ORDER BY 1"""

MAX_LINHAS_CONSULTA = 10000          # teto do gateway de consultas: o cadastro vem em páginas (LIMIT/OFFSET)


def so_digitos(texto) -> str:
    return "".join(c for c in str(texto or "") if c.isdigit())


@dataclass
class ProdutoFlex:
    codigo: str
    descricao: str
    ncm: str
    trib: str
    trbs: str = ""
    grupo: str = ""
    status: str = ""
    ean: str = ""            # código de barras do cadastro (liga o produto às notas de compra)


@dataclass
class TributacaoVenda:
    """A linha da venda no PDV de um código de tributação."""
    codigo: str
    descricao: str
    simbolo: str
    cst_icms: str
    aliq_icms: Decimal
    red_bc: Decimal
    cst_pis: str
    cst_cofins: str = ""
    inicio: str | None = None
    fim: str | None = None

    @property
    def tratamento(self) -> tuple:
        """O que define o imposto na venda: CST e alíquota do ICMS, redução de base e CST de PIS/COFINS."""
        return (self.cst_icms, self.aliq_icms.quantize(Decimal("0.01")), self.red_bc.quantize(Decimal("0.01")),
                self.cst_pis)

    def vale_em(self, dia: date) -> bool:
        return (not self.inicio or self.inicio[:10] <= dia.isoformat()) and (not self.fim or self.fim[:10] >= dia.isoformat())


@dataclass
class CadastroFlex:
    produtos: list[ProdutoFlex] = field(default_factory=list)
    tributacao: dict[str, list[TributacaoVenda]] = field(default_factory=dict)
    ncm_pis: dict[str, list[list[str]]] = field(default_factory=dict)     # NCM -> [[natureza, CST de saída], ...]

    def para_json(self) -> bytes:
        dados = {"produtos": [asdict(p) for p in self.produtos],
                 "tributacao": [asdict(t) for linhas in self.tributacao.values() for t in linhas],
                 "ncm_pis": self.ncm_pis}
        return gzip.compress(json.dumps(dados, default=str, separators=(",", ":")).encode())

    @classmethod
    def de_json(cls, dados: bytes) -> CadastroFlex:
        d = json.loads(gzip.decompress(dados))
        c = cls([ProdutoFlex(**p) for p in d["produtos"]], {}, d["ncm_pis"])
        for t in d["tributacao"]:
            t["aliq_icms"], t["red_bc"] = Decimal(t["aliq_icms"]), Decimal(t["red_bc"])
            c.tributacao.setdefault(t["codigo"], []).append(TributacaoVenda(**t))
        return c


def _d(v) -> Decimal:
    return Decimal(str(v)) if v not in (None, "") else Decimal(0)


def montar(produtos: list[dict], tributacao: list[dict], ncm_pis: list[dict]) -> CadastroFlex:
    """O cadastro a partir das linhas das três consultas (de qualquer fonte)."""
    c = CadastroFlex()
    vistos = set()
    for p in produtos:
        codigo = so_digitos(p["codigo"]).lstrip("0") or "0"
        if codigo in vistos:                     # páginas que se sobrepõem não duplicam
            continue
        vistos.add(codigo)
        c.produtos.append(ProdutoFlex(codigo, (p.get("descricao") or "").strip(), so_digitos(p.get("ncm")),
                                      (p.get("trib") or "").strip(), (p.get("trbs") or "").strip(),
                                      (p.get("grupo") or "").strip(), (p.get("status") or "").strip(),
                                      gtin_global(so_digitos(p.get("ean")))))
    for t in tributacao:
        codigo = (t["trib_codigo"] or "").strip()
        c.tributacao.setdefault(codigo, []).append(TributacaoVenda(
            codigo, (t.get("trib_descricao") or "").strip(), (t.get("simbolo") or "").strip(),
            (t.get("cst_icms") or "").strip(), _d(t.get("aliq_icms")), _d(t.get("red_bc")),
            (t.get("cst_pis") or "").strip(), (t.get("cst_cofins") or "").strip(),
            str(t["inicio"])[:10] if t.get("inicio") else None, str(t["fim"])[:10] if t.get("fim") else None))
    for n in ncm_pis:
        ncm = so_digitos(n["ncm_pis"]).zfill(8)
        c.ncm_pis.setdefault(ncm, []).append([(n.get("natureza") or "").strip(), (n.get("cst_saida") or "").strip()])
    return c


def ler_resultados(arquivos: list[Path]) -> CadastroFlex:
    """Resultados das consultas em JSON, cada arquivo reconhecido pelas colunas."""
    partes: dict[str, list[dict]] = {"produtos": [], "tributacao": [], "ncm_pis": []}
    for arquivo in arquivos:
        with open(arquivo, encoding="utf-8") as f:
            dados = json.load(f)
        linhas = dados.get("rows") or []
        if dados.get("truncated"):
            raise ValueError(f"{Path(arquivo).name}: resultado cortado pelo teto de linhas; consulte em páginas menores.")
        if not linhas:
            continue
        colunas = set(linhas[0])
        tipo = ("produtos" if "trib" in colunas else "tributacao" if "trib_codigo" in colunas
                else "ncm_pis" if "ncm_pis" in colunas else None)
        if tipo is None:
            raise ValueError(f"{Path(arquivo).name}: não é resultado das consultas do cadastro do Flex.")
        partes[tipo] += linhas
    if not partes["produtos"] or not partes["tributacao"]:
        raise ValueError("Faltam os produtos ou a tributação: são três consultas (produtos, tributação, PIS/COFINS).")
    return montar(partes["produtos"], partes["tributacao"], partes["ncm_pis"])


def consulta_tributacao(uf: str) -> str:
    if not (len(uf) == 2 and uf.isalpha()):
        raise ValueError(f"UF inválida: {uf!r}")
    return TRIBUTACAO.format(uf=uf.upper())


def ler_do_banco(fonte, uf: str) -> CadastroFlex:
    """Direto do banco do ERP (ingest/flex_banco.FonteFlex com RTP_FLEX_ERP_URL)."""
    return montar(fonte.consulta("erp", PRODUTOS), fonte.consulta("erp", consulta_tributacao(uf)),
                  fonte.consulta("erp", NCM_PIS_COFINS))
