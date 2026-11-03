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
from collections import Counter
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
# Sem notas de compra, o grupo do Flex só opina com pelo menos 5 outros produtos e 75% deles no mesmo NCM: grupo
# pequeno ou dividido erra (ex.: milho verde fresco num grupo com milho congelado mudaria o ICMS para ST).
VIZINHOS_MINIMO, VIZINHOS_CONSENSO = 5, Decimal("0.75")
# Trocar o código por um do NCM com outra tributação muda o imposto da venda: nunca é confiança alta (nem entra no
# aceite em lote) — a variação certa (-00, -01...) quem escolhe é o fiscal.
MUDA_TRIBUTACAO = (" Atenção: nenhum código do NCM tem a tributação de hoje; a troca muda o imposto da venda — confira"
                   " a variação.")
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


def formatar_ncm(ncm: str) -> str:
    return f"{ncm[:4]}.{ncm[4:6]}.{ncm[6:]}" if len(ncm) == 8 else ncm


@dataclass
class DeclaracaoNCM:
    valor: Decimal = Decimal(0)
    fornecedores: set[str] = field(default_factory=set)
    notas: set[str] = field(default_factory=set)


@dataclass
class Evidencias:
    """O NCM que os fornecedores declaram nas notas de compra, por EAN (transferências da própria empresa ficam fora:
    repetem o cadastro dela)."""
    por_ean: dict[str, dict[str, DeclaracaoNCM]] = field(default_factory=dict)

    def adicionar(self, ean: str, ncm: str, valor: Decimal, fornecedor: str, nota: str):
        d = self.por_ean.setdefault(ean, {}).setdefault(ncm, DeclaracaoNCM())
        d.valor += valor
        d.fornecedores.add(fornecedor)
        d.notas.add(nota)

    @classmethod
    def das_compras(cls, itens, raiz: str) -> Evidencias:
        """A partir dos itens da análise (engine.cenarios.ResultadoItem) de entrada."""
        e = cls()
        for r in itens:
            fornecedor = r.contraparte.cnpj if r.contraparte else ""
            if r.direcao == "entrada" and r.item.gtin and len(r.item.ncm) == 8 and fornecedor[:8] != raiz:
                e.adicionar(r.item.gtin, r.item.ncm, r.item.valor_operacao, fornecedor, r.documento.chave)
        return e


@dataclass
class Sugestao:
    ncm: str
    trib: str
    confianca: str            # alta | media
    motivo: str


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
    codigos_do_ncm: list[tuple[str, str]] = field(default_factory=list)    # (códigos, tributação na venda)
    pis_esperado: str = ""
    ean: str = ""
    fornecedores: str = ""             # o que os fornecedores declaram, em texto
    sugestao: Sugestao | None = None

    @property
    def fora_do_padrao(self) -> bool:
        return self.ncm_do_codigo is None

    def corrige(self, ncm: str, trib: str) -> str:
        """O que uma correção (ncm, trib) muda neste produto: ncm, codigo, os dois ou nada."""
        return {(True, True): "os dois", (True, False): "ncm", (False, True): "codigo"}.get(
            (ncm != self.ncm, trib != self.trib), "")


class IndiceCodigos:
    """Os códigos de tributação do Flex por NCM, a tributação vigente na venda de cada um e quantos produtos de cada
    NCM usam cada código (para sugerir o código mais usado do NCM)."""

    def __init__(self, c: CadastroFlex, hoje: date):
        self.trib = {codigo: _vigentes(linhas, hoje) for codigo, linhas in c.tributacao.items()}
        self.existentes = set(self.trib) | {p.trib for p in c.produtos if p.trib}
        self.por_ncm: dict[str, list[str]] = {}
        for codigo in self.trib:
            if m := _PADRAO.fullmatch(codigo):
                self.por_ncm.setdefault(m.group(1), []).append(codigo)
        self.grupos = sorted({(_grupo(n), n) for n in self.por_ncm}, key=lambda g: -len(g[0]))   # mais estreito antes
        self.uso = Counter((p.ncm, p.trib) for p in c.produtos)

    def codigos_do(self, ncm: str) -> list[str]:
        """Os códigos do NCM; sem eles, os do grupo mais estreito que contém o NCM."""
        if ncm in self.por_ncm:
            return sorted(self.por_ncm[ncm])
        for grupo, _ in self.grupos:
            if ncm.startswith(grupo):
                return sorted(c for g, n in self.grupos if g == grupo for c in self.por_ncm[n])
        return []

    def melhor(self, ncm: str) -> str | None:
        """O código do NCM que mais produtos com esse NCM usam (empate: o de menor número)."""
        codigos = self.codigos_do(ncm)
        return min(codigos, key=lambda cod: (-self.uso[(ncm, cod)], cod)) if codigos else None

    def descricao(self, codigo: str) -> str:
        return _descrever_linhas(self.trib.get(codigo, []))

    def para_o_ncm(self, ncm: str, codigo_atual: str) -> tuple[str | None, bool]:
        """O código do NCM para pôr no lugar do atual: de preferência um com a mesma tributação na venda (só acerta o
        cadastro); senão, o mais usado do NCM. Devolve também se a tributação da venda fica a mesma."""
        atuais = {t.tratamento for t in self.trib.get(codigo_atual, [])}
        iguais = [c for c in self.codigos_do(ncm) if any(t.tratamento in atuais for t in self.trib[c])]
        if iguais:
            return min(iguais, key=lambda cod: (-self.uso[(ncm, cod)], cod)), True
        return self.melhor(ncm), False


def confere(ncm: str, ncm_do_codigo: str | None) -> bool:
    return ncm_do_codigo is not None and (ncm_do_codigo == ncm or ncm.startswith(_grupo(ncm_do_codigo)))


def _sugerir(p, ncm_do_codigo: str | None, indice: IndiceCodigos, declarado: dict[str, DeclaracaoNCM],
             vizinhos: Counter) -> tuple[Sugestao | None, str]:
    """Avaliação prévia do NCM: os fornecedores (notas de compra do mesmo EAN) e, sem eles, os outros produtos do
    mesmo grupo do Flex dizem qual lado está certo — o NCM do produto ou o do código. Devolve a sugestão e o que os
    fornecedores declaram, em texto."""
    texto = ""
    if declarado:
        total = sum((d.valor for d in declarado.values()), Decimal(0))
        ncm_f, d = max(declarado.items(), key=lambda kv: (kv[1].valor, kv[0]))
        outras = sum(len(x.notas) for n, x in declarado.items() if n != ncm_f)
        texto = (f"{formatar_ncm(ncm_f)} em {len(d.notas)} nota(s) de {len(d.fornecedores)} fornecedor(es)"
                 + (f"; outros NCMs em {outras} nota(s)" if outras else ""))
        firme = bool(total) and d.valor / total >= Decimal("0.8") and (len(d.notas) >= 2 or len(d.fornecedores) >= 2)
        if ncm_f != p.ncm and confere(ncm_f, ncm_do_codigo):
            return Sugestao(ncm_f, p.trib, "alta" if firme else "media",
                            "Corrigir o NCM: os fornecedores declaram o NCM do código tributário."), texto
        if ncm_f == p.ncm:
            cod, mesma = indice.para_o_ncm(p.ncm, p.trib) if ncm_do_codigo is not None else (None, False)
            if cod and cod != p.trib:
                return Sugestao(p.ncm, cod, "alta" if firme and mesma else "media",
                                "Corrigir o código: os fornecedores confirmam o NCM do produto."
                                + ("" if mesma else MUDA_TRIBUTACAO)), texto
            return None, texto
        cod = indice.melhor(ncm_f) if ncm_do_codigo is not None else p.trib
        return Sugestao(ncm_f, cod or p.trib, "media",
                        "Os fornecedores declaram outro NCM, diferente do produto e do código."), texto
    total = sum(vizinhos.values())
    if ncm_do_codigo is None or total < VIZINHOS_MINIMO:
        return None, texto
    ncm_g, n = vizinhos.most_common(1)[0]
    if n / total < VIZINHOS_CONSENSO:
        return None, texto
    motivo = f"No grupo do Flex, {n} de {total} produtos usam o NCM {formatar_ncm(ncm_g)}"
    if ncm_g != p.ncm and confere(ncm_g, ncm_do_codigo):
        return Sugestao(ncm_g, p.trib, "media", motivo + ", o mesmo do código tributário: corrigir o NCM."), texto
    if ncm_g == p.ncm:
        cod, mesma = indice.para_o_ncm(p.ncm, p.trib)
        if cod and cod != p.trib:
            return Sugestao(p.ncm, cod, "media", motivo + ", o mesmo do produto: corrigir o código."
                            + ("" if mesma else MUDA_TRIBUTACAO)), texto
    return None, texto


@dataclass
class Revisao:
    linhas: list[Linha]
    ativos: int
    venda_total: Decimal
    por_situacao: dict[str, tuple[int, int, Decimal]]       # situação -> (produtos, com venda, venda)
    indice: IndiceCodigos | None = None
    com_fornecedores: bool = False                         # a evidência das notas de compra entrou na avaliação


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


def revisar(c: CadastroFlex, vendas: dict[str, Decimal], hoje: date | None = None,
            evidencias: Evidencias | None = None, eans: dict[str, str] | None = None) -> Revisao:
    """As divergências do cadastro, das mais vendidas para as menos, com a avaliação prévia do NCM. `vendas`: código
    do produto -> valor vendido; `eans`: código -> EAN visto nas vendas, para os produtos sem EAN no cadastro."""
    indice = IndiceCodigos(c, hoje or date.today())
    trib = indice.trib
    ncms_do_grupo: dict[str, Counter] = {}
    for p in c.produtos:
        if p.grupo and len(p.ncm) == 8:
            ncms_do_grupo.setdefault(p.grupo, Counter())[p.ncm] += 1
    linhas, contagem = [], {k: [0, 0, Decimal(0)] for k in SITUACOES}
    for p in c.produtos:
        atual = trib.get(p.trib, [])
        m = _PADRAO.fullmatch(p.trib)
        ncm_do_codigo = m.group(1) if m else None
        bate = confere(p.ncm, ncm_do_codigo)
        do_ncm = [] if bate else [cod for cod in indice.codigos_do(p.ncm) if cod != p.trib]
        situacao = None
        if not bate:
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
        ean = p.ean or (eans or {}).get(p.codigo, "")
        sugestao, fornecedores = None, ""
        if not bate:
            vizinhos = Counter(ncms_do_grupo.get(p.grupo, Counter()))
            vizinhos[p.ncm] -= 1                                   # o próprio produto não conta
            sugestao, fornecedores = _sugerir(p, ncm_do_codigo, indice,
                                              (evidencias.por_ean.get(ean, {}) if evidencias and ean else {}),
                                              +vizinhos)
        linhas.append(Linha(p.codigo, p.descricao, p.grupo, p.ncm, p.trib, ncm_do_codigo, venda, situacao,
                            _descrever_linhas(atual) or "código sem linha de venda no PDV", _agrupar(do_ncm, trib),
                            pis_esperado, ean, fornecedores, sugestao))
        n = contagem[situacao]
        n[0] += 1
        n[1] += 1 if venda else 0
        n[2] += venda
    ordem = list(SITUACOES)
    linhas.sort(key=lambda l: (-l.venda, ordem.index(l.situacao), l.descricao))
    return Revisao(linhas, len(c.produtos), sum(vendas.values(), Decimal(0)),
                   {k: (v[0], v[1], v[2]) for k, v in contagem.items()}, indice, evidencias is not None)


def completar_pela_tabela(linhas: list[Linha], descricoes: dict[str, str | None]):
    """Com a tabela oficial de NCM (descricoes: NCM -> descrição, None se não existe): NCM do produto inexistente e o
    do código existente pede corrigir o NCM, quando nada melhor foi sugerido."""
    for l in linhas:
        if (l.sugestao is None and l.ncm_do_codigo and l.ncm in descricoes and descricoes[l.ncm] is None
                and descricoes.get(l.ncm_do_codigo)):
            l.sugestao = Sugestao(l.ncm_do_codigo, l.trib, "media",
                                  "O NCM do produto não existe na tabela vigente; o do código existe.")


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


def validar_correcao(p, ncm: str, trib: str, indice: IndiceCodigos, descricao_ncm=None) -> tuple[list[str], list[str]]:
    """(erros, avisos) de uma correção do produto `p` (ProdutoFlex) para (ncm, trib). `descricao_ncm`: NCM ->
    descrição oficial ou None se não existe (calculadora); sem ela o NCM não é conferido na tabela."""
    erros, avisos = [], []
    if not (len(ncm) == 8 and ncm.isdigit()):
        erros.append(f"O NCM precisa ter 8 dígitos (veio {ncm or 'vazio'}).")
    elif descricao_ncm is None:
        avisos.append("NCM não conferido na tabela oficial (calculadora indisponível).")
    elif descricao_ncm(ncm) is None:
        erros.append(f"O NCM {formatar_ncm(ncm)} não existe na tabela vigente.")
    if trib not in indice.existentes:
        erros.append(f"O código tributário {trib or 'vazio'} não existe no Flex.")
    if ncm == p.ncm and trib == p.trib:
        erros.append("Nada mudou: o NCM e o código tributário são os de hoje no Flex.")
    m = _PADRAO.fullmatch(trib)
    if not erros and m and not confere(ncm, m.group(1)):
        avisos.append(f"O código {trib} é do NCM {formatar_ncm(m.group(1))}: com o NCM {formatar_ncm(ncm)} o produto "
                      f"continua divergente.")
    return erros, avisos


def exportar_correcoes(correcoes, destino: Path | BinaryIO, titulo: str):
    """Planilha para o Flex: aba "Importar" só com código interno, NCM e código tributário (os valores corretos) e aba
    "Conferência" com o antes e depois, o motivo e quem decidiu."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Importar"
    ws.append(["Código interno", "NCM", "Código tributário"])
    for cel in ws[1]:
        cel.font = Font(bold=True)
    for c in correcoes:
        ws.append([int(c.codigo) if c.codigo.isdigit() else c.codigo, c.ncm, c.trib])
        ws.cell(ws.max_row, 2).number_format = "@"                 # NCM como texto: mantém os zeros à esquerda
    for letra, largura in (("A", 16), ("B", 12), ("C", 20)):
        ws.column_dimensions[letra].width = largura
    conf = wb.create_sheet("Conferência")
    conf.append([titulo])
    conf["A1"].font = Font(bold=True, size=13)
    colunas = [("Código interno", 14), ("Descrição", 40), ("NCM antes", 12), ("NCM correto", 12),
               ("Código tributário antes", 18), ("Código tributário correto", 18), ("O que muda", 12),
               ("Origem", 12), ("Motivo", 50), ("Quem", 22), ("Quando", 17)]
    conf.append([c[0] for c in colunas])
    cab = conf.max_row
    for cel in conf[cab]:
        cel.fill, cel.font = PatternFill("solid", fgColor="1F3864"), Font(color="FFFFFF", bold=True)
        cel.alignment = Alignment(wrap_text=True, vertical="center")
    for c in correcoes:
        muda = {(True, True): "os dois", (True, False): "NCM", (False, True): "código"}.get(
            (c.ncm != c.ncm_antes, c.trib != c.trib_antes), "")
        conf.append([c.codigo, c.descricao, c.ncm_antes, c.ncm, c.trib_antes, c.trib, muda, c.origem, c.motivo,
                     c.usuario, c.atualizado_em.strftime("%d/%m/%Y %H:%M") if c.atualizado_em else ""])
    for i, (_, largura) in enumerate(colunas, start=1):
        conf.column_dimensions[get_column_letter(i)].width = largura
    conf.freeze_panes = conf.cell(row=cab + 1, column=1)
    wb.save(destino)
