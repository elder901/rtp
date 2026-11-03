"""Revisão de cadastro: o código de tributação de cada produto no Flex confere com o NCM dele?

O código de tributação nasce do NCM ("19053100-00"); código terminado em zeros vale para o grupo ("02071400-01" cobre
a subposição 0207.14). Quando o NCM do produto é outro, o produto pode estar usando a tributação de um NCM vizinho: às
vezes dá no mesmo, às vezes muda o ICMS ou o PIS/COFINS da venda. Para separar os dois casos, a tributação da venda no
PDV pelo código atual é comparada com a dos códigos do NCM do produto. Códigos sem NCM ("90007", produção própria e
uso e consumo) não têm com o que conferir pelo nome: ficam num grupo à parte, com a mesma comparação.

Situações, da mais grave para a menos:
- tratamento: NCM diferente do código e a venda sai com ICMS/PIS/COFINS diferente do que os códigos do NCM do
  produto dariam;
- sem_codigo: NCM diferente do código e o NCM do produto não tem código de tributação para comparar;
- pis_ncm: o CST de PIS/COFINS da venda difere do esperado na tabela de PIS/COFINS por NCM do próprio Flex;
- codigo_proprio: código sem NCM (produção própria, uso e consumo), para validar;
- mesmo_tratamento: NCM diferente, mas a venda sai igual à dos códigos do NCM do produto (acerto de cadastro).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import BinaryIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.ingest.cadastro_flex import CadastroFlex, TributacaoVenda

SITUACOES = {
    "tratamento": "NCM diferente do código e venda com tributação diferente",
    "sem_codigo": "NCM diferente do código, sem código do NCM para comparar",
    "pis_ncm": "PIS/COFINS diferente da tabela por NCM do Flex",
    "codigo_proprio": "Código próprio, sem NCM (produção, uso e consumo)",
    "mesmo_tratamento": "NCM diferente do código, mesma tributação na venda",
}
_PADRAO = re.compile(r"(\d{8})-\d+")
PIS_COFINS = {"01": "tributado", "02": "alíq. diferenciada", "04": "monofásico", "05": "ST", "06": "alíq. zero",
              "07": "isento", "08": "sem incidência", "09": "suspensão", "49": "outras saídas"}


def descrever(t: TributacaoVenda) -> str:
    cst = t.cst_icms[-2:]
    if cst == "60":
        icms = "ICMS ST"
    elif cst in ("40", "41", "50"):
        icms = {"40": "ICMS isento", "41": "ICMS não tributado", "50": "ICMS suspenso"}[cst]
    else:
        icms = f"ICMS {t.aliq_icms.normalize():f}%".replace(".", ",")
        if t.red_bc:
            icms += f" red. {t.red_bc.normalize():f}%".replace(".", ",")
    pis = f"PIS/COFINS {t.cst_pis}" + (f" ({PIS_COFINS[t.cst_pis]})" if t.cst_pis in PIS_COFINS else "")
    return f"{icms} (CST {t.cst_icms}) · {pis}"


@dataclass
class Linha:
    codigo: str
    descricao: str
    grupo: str
    ncm: str
    trib: str
    ncm_do_codigo: str | None          # None: código fora do padrão NCM-xx
    venda: Decimal
    situacao: str
    tributacao_atual: str
    codigos_do_ncm: list[tuple[str, str]] = field(default_factory=list)    # (código, tributação na venda)
    pis_esperado: str = ""

    @property
    def fora_do_padrao(self) -> bool:
        return self.ncm_do_codigo is None


@dataclass
class Revisao:
    linhas: list[Linha]
    ativos: int
    venda_total: Decimal
    por_situacao: dict[str, tuple[int, int, Decimal]]       # situação -> (produtos, com venda, venda)


def _descrever_linhas(linhas: list[TributacaoVenda]) -> str:
    return " | ".join(dict.fromkeys(descrever(t) for t in linhas))


def _agrupar(codigos: list[str], trib: dict[str, list[TributacaoVenda]]) -> list[tuple[str, str]]:
    """Os códigos com a mesma tributação na venda juntos: ("19059090-00, -01, -03", tributação)."""
    por_tributacao: dict[str, list[str]] = {}
    for cod in codigos:
        por_tributacao.setdefault(_descrever_linhas(trib[cod]), []).append(cod)
    saida = []
    for descricao, cods in por_tributacao.items():
        texto = cods[0]
        for anterior, cod in zip(cods, cods[1:]):
            mesmo_ncm = "-" in cod and anterior.split("-")[0] == cod.split("-")[0]
            texto += ", " + ("-" + cod.split("-", 1)[1] if mesmo_ncm else cod)
        saida.append((texto, descricao))
    return saida


def _grupo(ncm_do_codigo: str) -> str:
    """O NCM do código sem os zeros do fim: o grupo que ele cobre (no mínimo a posição, 4 dígitos)."""
    grupo = ncm_do_codigo.rstrip("0")
    return grupo if len(grupo) >= 4 else ncm_do_codigo[:4]


def _vigentes(linhas: list[TributacaoVenda], hoje: date) -> list[TributacaoVenda]:
    validas = [t for t in linhas if t.vale_em(hoje)]
    return validas or linhas


def revisar(c: CadastroFlex, vendas: dict[str, Decimal], hoje: date | None = None) -> Revisao:
    """As divergências do cadastro, das mais vendidas para as menos. `vendas`: código do produto -> valor vendido."""
    hoje = hoje or date.today()
    trib = {codigo: _vigentes(linhas, hoje) for codigo, linhas in c.tributacao.items()}
    por_ncm: dict[str, list[str]] = {}
    for codigo in trib:
        if m := _PADRAO.fullmatch(codigo):
            por_ncm.setdefault(m.group(1), []).append(codigo)
    grupos = sorted({(_grupo(n), n) for n in por_ncm}, key=lambda g: -len(g[0]))      # o grupo mais estreito primeiro

    def codigos_do(ncm: str) -> list[str]:
        """Os códigos do NCM; sem eles, os do grupo mais estreito que contém o NCM."""
        if ncm in por_ncm:
            return sorted(por_ncm[ncm])
        for grupo, n in grupos:
            if ncm.startswith(grupo):
                return sorted(c for g, n2 in grupos if g == grupo for c in por_ncm[n2])
        return []

    linhas, contagem = [], {k: [0, 0, Decimal(0)] for k in SITUACOES}
    for p in c.produtos:
        atual = trib.get(p.trib, [])
        m = _PADRAO.fullmatch(p.trib)
        ncm_do_codigo = m.group(1) if m else None
        confere = ncm_do_codigo is not None and (ncm_do_codigo == p.ncm or p.ncm.startswith(_grupo(ncm_do_codigo)))
        do_ncm = [] if confere else [cod for cod in codigos_do(p.ncm) if cod != p.trib]
        situacao = None
        if not confere:
            tratamentos = {t.tratamento for t in atual}
            iguais = any(t.tratamento in tratamentos for cod in do_ncm for t in trib[cod])
            if ncm_do_codigo is None:
                situacao = "codigo_proprio"
            elif not do_ncm:
                situacao = "sem_codigo"
            else:
                situacao = "mesmo_tratamento" if iguais else "tratamento"
        pis_esperado = ""
        esperados = sorted({cst for _, cst in c.ncm_pis.get(p.ncm, []) if cst})
        if esperados and atual and all(t.cst_pis not in esperados for t in atual):
            pis_esperado = " ou ".join(cst + (f" ({PIS_COFINS[cst]})" if cst in PIS_COFINS else "") for cst in esperados)
            if situacao in (None, "codigo_proprio", "mesmo_tratamento"):
                situacao = "pis_ncm"
        if situacao is None:
            continue
        venda = vendas.get(p.codigo, Decimal(0))
        linhas.append(Linha(p.codigo, p.descricao, p.grupo, p.ncm, p.trib, ncm_do_codigo, venda, situacao,
                            _descrever_linhas(atual) or "código sem linha de venda no PDV", _agrupar(do_ncm, trib),
                            pis_esperado))
        n = contagem[situacao]
        n[0] += 1
        n[1] += 1 if venda else 0
        n[2] += venda
    ordem = list(SITUACOES)
    linhas.sort(key=lambda l: (-l.venda, ordem.index(l.situacao), l.descricao))
    return Revisao(linhas, len(c.produtos), sum(vendas.values(), Decimal(0)),
                   {k: (v[0], v[1], v[2]) for k, v in contagem.items()})


def exportar(r: Revisao, destino: Path | BinaryIO, titulo: str, subtitulo: str):
    wb = Workbook()
    ws = wb.active
    ws.title = "Revisão de cadastro"
    ws.append([titulo])
    ws.append([subtitulo])
    ws.append(["Como usar: comece pelas linhas de tributação diferente com mais venda; corrija o NCM do produto ou "
               "aponte o código de tributação do NCM certo no cadastro do Flex."])
    ws["A1"].font = Font(bold=True, size=13)
    colunas = [("Situação", 34), ("Código", 10), ("Descrição", 40), ("Grupo", 22), ("NCM do produto", 12),
               ("Código de tributação", 16), ("NCM do código", 12), ("Tributação na venda (código atual)", 46),
               ("Códigos do NCM do produto", 46), ("PIS/COFINS pela tabela do NCM", 18), ("Venda NFC-e (R$)", 16)]
    ws.append([c[0] for c in colunas])
    cab = ws.max_row
    for cel in ws[cab]:
        cel.fill, cel.font = PatternFill("solid", fgColor="1F3864"), Font(color="FFFFFF", bold=True)
        cel.alignment = Alignment(wrap_text=True, vertical="center")
    grave = PatternFill("solid", fgColor="FFE1DE")
    for l in r.linhas:
        ws.append([SITUACOES[l.situacao], l.codigo, l.descricao, l.grupo, l.ncm, l.trib,
                   l.ncm_do_codigo or "fora do padrão", l.tributacao_atual,
                   "\n".join(f"{cod}: {t}" for cod, t in l.codigos_do_ncm) or "—", l.pis_esperado or "—",
                   float(l.venda)])
        if l.situacao == "tratamento":
            for cel in ws[ws.max_row]:
                cel.fill = grave
    for i, (_, largura) in enumerate(colunas, start=1):
        ws.column_dimensions[get_column_letter(i)].width = largura
    for cel in ws[get_column_letter(len(colunas))][cab:]:
        cel.number_format = "#,##0.00"
    ws.freeze_panes = ws.cell(row=cab + 1, column=1)
    ws.auto_filter.ref = f"A{cab}:{get_column_letter(len(colunas))}{ws.max_row}"
    wb.save(destino)
