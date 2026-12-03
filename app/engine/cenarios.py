"""Cenário atual x cenário da reforma, item a item.

Premissa central: o valor líquido (preço sem nenhum tributo sobre consumo) é mantido. Sobre ele se aplicam
os tributos atuais (como estão no XML) e os da reforma em cada ano da transição. Assim a diferença mostra
quanto o preço precisaria mudar para manter a mesma receita líquida (saídas) ou quanto o custo efetivo de
compra muda depois dos créditos (entradas).
"""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from decimal import Decimal

from app.calculadora.client import AliquotaEfetiva, CalculadoraIndisponivel, CalculadoraRTC, Chave, ErroCalculadora
from app.engine.premissas import TRANSICAO, Premissas
from app.localidades import CODIGO_UF
from app.parser.nfe import Documento, Item, Participante

ZERO = Decimal("0")
PIS_COFINS_NAO_CUMULATIVO = Decimal("0.0925")
# CST de PIS do fornecedor em que a aquisição não está sujeita à contribuição e por isso não gera crédito
# (Lei 10.833/2003, art. 3º, § 2º, II): monofásico, ST, alíquota zero, isenção, sem incidência, suspensão.
CST_PIS_SEM_CREDITO = {"04", "05", "06", "07", "08", "09"}
# CST de PIS do fabricante ou importador no regime monofásico (alíquota diferenciada / por unidade de medida: bebidas
# frias, perfumaria, medicamentos, autopeças, combustíveis). A nota traz PIS/COFINS destacado, mas quem compra para
# revender não tem crédito (Lei 10.833/2003, art. 3º, I, "b"; bebidas frias: Lei 13.097/2015) e revende com alíquota
# zero. Na indústria, o insumo monofásico dá crédito (art. 3º, II).
CST_PIS_MONOFASICO_FABRICANTE = {"02", "03"}
# CST/CSOSN de ICMS com cobrança por substituição tributária na própria nota.
CST_ICMS_COM_ST = {"10", "30", "70", "201", "202", "203"}
CLASSIFICACAO_PADRAO = ("000", "000001")  # tributação integral
# cClassTrib cuja aplicação depende do NCM estar no anexo da LC 214/2025 (conferido na calculadora, endpoint
# ncm-aplicavel). Ordem: maior redução primeiro. Medicamentos (200009/200032) ficam de fora: dependem do registro
# na Anvisa, não do NCM.
ANEXOS_POR_NCM = (("200", "200003"),   # Anexo I: cesta básica nacional, redução de 100%
                  ("200", "200014"),   # Anexo XV: hortícolas, frutas e ovos, redução de 100%
                  ("200", "200034"),   # Anexo VII: alimentos destinados ao consumo humano, redução de 60%
                  ("200", "200035"))   # Anexo VIII: higiene pessoal e limpeza, redução de 60%
# Itens dos anexos que, dentro de um código NCM residual ("Outros/Outras"), valem só para um produto descrito na
# LC 214 — a calculadora valida só o NCM. Neles a presunção pelo NCM exige que a descrição do produto confirme;
# sem isso fica a tributação integral e o produto vai para revisão. (cClassTrib, NCM) -> termos aceitos.
DESCRICAO_EXIGIDA_NO_ANEXO = {
    ("200003", "21069090"): ("FORMULA",),             # Anexo I, itens 4 e 26: fórmulas infantis e dietoterápicas
    ("200003", "19012010"): ("FRANCES",),             # Anexo I, item 16: pão francês e a sua pré-mistura
    ("200003", "19012090"): ("FRANCES",),
    ("200003", "19059090"): ("FRANCES",),
    ("200003", "19019090"): ("PROTEINA",),            # Anexo I, item 24: farinha com baixo teor de proteína
    ("200034", "22029900"): ("LACT", "LEITE", "IOG", "ACHOCOLAT", "KEFIR"),   # Anexo VII, item 2: bebidas lácteas
}

# CFOPs de venda de produção do próprio estabelecimento: quem vende é o fabricante, e é nele que o Imposto
# Seletivo é cobrado (primeiro fornecimento). Nas revendas o IS já foi cobrado antes (cClassTrib IS 200007).
CFOP_PRODUCAO_PROPRIA = {"101", "103", "105", "107", "109", "111", "113", "116", "118", "122", "401", "402"}
# Unidades comerciais equivalentes a 1 unidade do IS para a parte ad rem (ex.: cigarro, VN = maço de 20).
UNIDADES_EQUIVALENTES_IS = {"VN": {"VN", "MC", "MACO", "MAÇO", "UN", "UND", "UNID"}}

# CFOPs onerosos considerados (3 últimos dígitos): vendas, vendas com ST, combustíveis, serviços.
CFOP_ONEROSOS = {f"{n:03d}" for n in [*range(101, 125), *range(401, 406), *range(651, 657), 933]}
# Devoluções de compra e de venda de mercadoria. Ficam fora da análise (não são abatidas das compras e das vendas);
# o alerta mostra o peso delas para saber se isso distorce o resultado.
CFOP_DEVOLUCAO = {"201", "202", "203", "204", "208", "209", "210", "410", "411", "412", "413", "660", "661", "662"}
DEVOLUCOES_RELEVANTES_PCT = Decimal("2")


@dataclass
class Empresa:
    cnpj: str
    nome: str
    regime: str          # "real" | "presumido" | "simples"
    uf: str
    cod_municipio: int


@dataclass
class Classificacao:
    cst: str
    cclasstrib: str
    origem: str  # "manual" | "fornecedor" (o que os fornecedores declaram p/ o produto) | "xml" | "anexo" | "padrao"


@dataclass
class ValoresCenario:
    tributos: Decimal      # tributos sobre consumo embutidos/somados ao preço
    creditos: Decimal = ZERO  # créditos que a empresa aproveita (só entradas)
    cbs: Decimal = ZERO
    ibs: Decimal = ZERO
    imposto_seletivo: Decimal = ZERO  # já incluído em tributos; nunca gera crédito

    def preco(self, valor_liquido: Decimal) -> Decimal:
        return valor_liquido + self.tributos

    def custo_ou_receita(self, valor_liquido: Decimal) -> Decimal:
        """Entrada: custo efetivo (preço - créditos). Saída: preço ao cliente."""
        return self.preco(valor_liquido) - self.creditos


@dataclass
class ResultadoItem:
    direcao: str
    documento: Documento
    item: Item
    contraparte: Participante
    classificacao: Classificacao
    atual: ValoresCenario
    anos: dict[int, ValoresCenario] = field(default_factory=dict)
    aliquotas: dict[int, AliquotaEfetiva] = field(default_factory=dict)
    imposto_seletivo: str = ""  # "" | cobrado (fabricante) | embutido (revendedor) | não incide (venda)


@dataclass
class Analise:
    empresa: Empresa
    premissas: Premissas
    itens: list[ResultadoItem]
    alertas: list[str]
    ignorados: int
    calculadora: dict = field(default_factory=dict)  # endereço e versão usados (rastreabilidade)
    aliquotas_usadas: dict = field(default_factory=dict)  # ano -> {"aliquotas": {...}, "origens": {...}}
    periodo: tuple = (None, None)                          # emissões analisadas (início, fim)
    imposto_seletivo_simulado: bool = False                # alíquotas do IS ainda simuladas na calculadora

    @property
    def versao_calculadora(self) -> str:
        c = self.calculadora
        if not c:
            return "não informada"
        if c.get("erro"):
            return f"indisponível ({c['erro'][:80]})"
        return f"app {c['versao_app']} · base de regras {c['versao_base']} de {c['data_base']} · {c['url']}"


@dataclass
class Classificacoes:
    """Ajustes manuais de classificação, buscados nesta ordem: EAN, código do produto, NCM.

    Chaves gravadas com prefixo ("ean:", "cod:", "ncm:"). Chaves sem prefixo são do formato antigo
    (código ou NCM) e continuam valendo para os dois.
    """
    por_ean: dict[str, tuple[str, str]] = field(default_factory=dict)
    por_codigo: dict[str, tuple[str, str]] = field(default_factory=dict)
    por_ncm: dict[str, tuple[str, str]] = field(default_factory=dict)

    @classmethod
    def de(cls, ajustes: "dict[str, tuple[str, str]] | Classificacoes | None") -> "Classificacoes":
        if isinstance(ajustes, Classificacoes):
            return ajustes
        c = cls()
        for chave, valor in (ajustes or {}).items():
            tipo, sep, resto = chave.partition(":")
            if sep and tipo == "ean":
                c.por_ean[resto] = valor
            elif sep and tipo == "cod":
                c.por_codigo[resto] = valor
            elif sep and tipo == "ncm":
                c.por_ncm[resto] = valor
            else:
                c.por_codigo.setdefault(chave, valor)
                c.por_ncm.setdefault(chave, valor)
        return c

    def buscar(self, item: Item) -> tuple[tuple[str, str], str] | None:
        """Retorna ((cst, cClassTrib), chave usada) ou None."""
        if item.gtin and item.gtin in self.por_ean:
            return self.por_ean[item.gtin], f"ean:{item.gtin}"
        if item.codigo_escopado in self.por_codigo:
            return self.por_codigo[item.codigo_escopado], f"cod:{item.codigo_escopado}"
        if item.codigo in self.por_codigo:          # ajuste antigo, sem o emitente: vale para o código de qualquer um
            return self.por_codigo[item.codigo], f"cod:{item.codigo}"
        if item.ncm in self.por_ncm:
            return self.por_ncm[item.ncm], f"ncm:{item.ncm}"
        return None


def _alertas_indicadores(sem_credito: dict[str, Decimal], anula_credito: dict[str, Decimal],
                         indicadores: dict[str, dict], ano: int, alertas: list[str]):
    """Efeitos dos indicadores de crédito da calculadora oficial que mudam o resultado e pedem conferência."""
    def nome(c: str) -> str:
        return f"{c} ({(indicadores.get(c) or {}).get('descricao', '')[:60]})"

    if sem_credito:
        maiores = sorted(sem_credito, key=sem_credito.get, reverse=True)[:3]
        alertas.append(f"Compras com classificação em que a calculadora oficial não dá crédito ao adquirente: "
                       f"R$ {_numero_br(sum(sem_credito.values()))} de CBS/IBS sem crédito em {ano} "
                       f"(ex.: {'; '.join(nome(c) for c in maiores)}). Confira a classificação do fornecedor.")
    if anula_credito:
        maiores = sorted(anula_credito, key=anula_credito.get, reverse=True)[:3]
        alertas.append(f"Vendas com classificação que anula o crédito da operação anterior (R$ "
                       f"{_numero_br(sum(anula_credito.values()))}; ex.: {'; '.join(nome(c) for c in maiores)}): o "
                       f"crédito das compras dessas mercadorias precisa ser estornado — confira; a análise não o tira.")


def _numero_br(n: Decimal, casas: int = 2) -> str:
    return f"{n:,.{casas}f}".replace(",", "_").replace(".", ",").replace("_", ".")


def _sem_acento(texto: str) -> str:
    return unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode().upper()


def anexo_do_produto(ncm: str, descricao: str, anexos: dict[str, tuple[str, str]]) -> tuple[str, str] | None:
    """O anexo de redução presumido pelo NCM, quando a descrição confirma os itens que exigem um produto específico."""
    classe = anexos.get(ncm)
    termos = DESCRICAO_EXIGIDA_NO_ANEXO.get((classe[1], ncm)) if classe else None
    if termos and not any(t in _sem_acento(descricao) for t in termos):
        return None
    return classe


def anexo_recusado(ncm: str, descricao: str, anexos: dict[str, tuple[str, str]]) -> bool:
    return ncm in anexos and anexo_do_produto(ncm, descricao, anexos) is None


def cede_ao_anexo(classe: tuple[str, str] | None, ncm: str, descricao: str, anexos: dict[str, tuple[str, str]]) -> bool:
    """O código genérico 000001 (tributação integral) declarado por fornecedor costuma ser o padrão do ERP de quem
    ainda não classificou: não prevalece sobre o anexo de redução em que a calculadora diz que o NCM se enquadra."""
    return (classe is not None and classe[1] == CLASSIFICACAO_PADRAO[1]
            and anexo_do_produto(ncm, descricao, anexos) is not None)


def _classificar(item: Item, ajustes: Classificacoes, anexos: dict[str, tuple[str, str]],
                 xml_incompativeis: set[tuple[str, str]] = frozenset(),
                 consenso: dict[str, tuple[str, str]] | None = None) -> Classificacao:
    """Uma classificação por produto, a mesma na compra e na venda: ajuste manual → o que os fornecedores declaram
    para o produto → XML do próprio item → anexo do NCM → padrão. Declaração genérica (000001) cede ao anexo."""
    achado = ajustes.buscar(item)
    if achado:
        (cst, cct), _ = achado
        return Classificacao(cst, cct, "manual")
    if consenso and item.chave in consenso and not cede_ao_anexo(consenso[item.chave], item.ncm, item.descricao,
                                                                  anexos):
        return Classificacao(*consenso[item.chave], "fornecedor")
    xml = _declarado_no_xml(item, xml_incompativeis)
    if xml and not cede_ao_anexo(xml, item.ncm, item.descricao, anexos):
        return Classificacao(*xml, "xml")
    anexo = anexo_do_produto(item.ncm, item.descricao, anexos)
    if anexo:
        return Classificacao(*anexo, "anexo")
    return Classificacao(*CLASSIFICACAO_PADRAO, "padrao")


def _declarado_no_xml(item: Item, xml_incompativeis: set[tuple[str, str]]) -> tuple[str, str] | None:
    if item.ibscbs and item.ibscbs.cclasstrib and (item.ibscbs.cclasstrib, item.ncm) not in xml_incompativeis:
        return item.ibscbs.cst, item.ibscbs.cclasstrib
    return None


def declaracoes_fornecedores(entradas, xml_incompativeis: set[tuple[str, str]]) -> dict[str, dict[tuple, Decimal]]:
    """Por produto (EAN, ou código do fornecedor sem EAN): valor comprado por (CST, cClassTrib) declarado no grupo
    IBSCBS das notas de compra, só os pares aceitos pela calculadora para o NCM."""
    pesos: dict[str, dict[tuple, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for it in entradas:
        if it.ibscbs and it.ibscbs.cclasstrib and (it.ibscbs.cclasstrib, it.ncm) not in xml_incompativeis:
            pesos[it.chave][(it.ibscbs.cst, it.ibscbs.cclasstrib)] += it.valor_operacao
    return pesos


def consenso_fornecedores(declaracoes: dict[str, dict[tuple, Decimal]]) -> dict[str, tuple[str, str]]:
    """A classificação de cada produto pelos fornecedores: a de maior valor comprado quando divergem."""
    return {k: max(v.items(), key=lambda kv: (kv[1], kv[0]))[0] for k, v in declaracoes.items() if v}


def anexos_por_ncm(calculadora: CalculadoraRTC, ncms: set[str]) -> dict[str, tuple[str, str]]:
    """NCM -> (CST, cClassTrib) do primeiro anexo de ANEXOS_POR_NCM em que a calculadora diz que o NCM se enquadra.

    É uma presunção pelo NCM: alguns itens dos anexos também exigem descrição (ex.: tipo de leite, de farinha), por
    isso a origem fica marcada como "anexo" e o produto pode ser ajustado na aba Classificação."""
    if not hasattr(calculadora, "ncm_aplicavel"):
        return {}

    def testar(ncm: str):
        for cst, cct in ANEXOS_POR_NCM:
            try:
                if calculadora.ncm_aplicavel(cct, ncm):
                    return ncm, (cst, cct)
            except CalculadoraIndisponivel:
                raise
            except ErroCalculadora:           # NCM fora da tabela vigente: a recusa aparece nos alertas do cálculo
                return ncm, None
        return ncm, None

    with ThreadPoolExecutor(max_workers=8) as pool:
        return {ncm: c for ncm, c in pool.map(testar, sorted(ncms)) if c}


def xml_incompativeis(calculadora: CalculadoraRTC, pares: set[tuple[str, str]]) -> set[tuple[str, str]]:
    """Pares (cClassTrib, NCM) informados pelo fornecedor que a calculadora não aceita (ex.: cesta básica para um NCM
    fora do Anexo I). Esses itens seguem para o anexo/padrão em vez de ficarem sem CBS/IBS."""
    if not hasattr(calculadora, "ncm_aplicavel"):
        return set()

    def testar(par: tuple[str, str]):
        cct, ncm = par
        try:
            return par, not calculadora.ncm_aplicavel(cct, ncm)
        except CalculadoraIndisponivel:
            raise
        except ErroCalculadora:               # NCM fora da tabela vigente: a recusa aparece nos alertas do cálculo
            return par, False

    with ThreadPoolExecutor(max_workers=8) as pool:
        return {par for par, ruim in pool.map(testar, sorted(pares)) if ruim}


def substituir_recusadas(aliquotas: dict[Chave, AliquotaEfetiva], calculadora: CalculadoraRTC,
                         nominais: dict[int, dict[str, float]], empresa: Empresa,
                         anexos: dict[str, tuple[str, str]]) -> None:
    """Classificação ou NCM recusado pela calculadora (cClassTrib que o NCM não admite, NCM fora da tabela vigente):
    em vez de CBS/IBS zerado, o item é calculado pelo anexo de redução em que o NCM se enquadra ou, sem anexo, com
    tributação integral (000001); se nem isso a calculadora aceita (NCM inexistente), pelas alíquotas nominais, sem
    redução e sem IS. O erro continua registrado para o alerta. Ficam de fora os monofásicos (CST 620, combustíveis):
    na revenda o imposto já foi cobrado na refinaria e o ad rem não é calculado nesta versão."""
    recusadas = [c for c, a in aliquotas.items() if a.erro and c.cst != "620"]
    if not recusadas:
        return
    faltam = {c.ncm for c in recusadas} - set(anexos)
    anexos = {**anexos, **anexos_por_ncm(calculadora, faltam)} if faltam else anexos
    trocas: dict[Chave, Chave | None] = {}
    for c in recusadas:
        # Sem a descrição do item: nos NCMs em que o anexo vale só para um produto específico, fica a integral.
        anexo = anexo_do_produto(c.ncm, "", anexos)
        cst, cct = anexo if anexo and anexo[1] != c.cclasstrib else CLASSIFICACAO_PADRAO
        trocas[c] = None if cct == c.cclasstrib else Chave(c.ncm, cst, cct, c.ano, c.is_cst, c.is_cclasstrib)
    pedidas = {k for k in trocas.values() if k}
    novas = calculadora.aliquotas(pedidas, nominais, empresa.uf, empresa.cod_municipio) if pedidas else {}
    for c, k in trocas.items():
        nova = novas.get(k) if k else None
        if nova is not None and not nova.erro:
            # cópia: o objeto da calculadora fica no cache dela e serve a outras chaves
            aliquotas[c] = replace(nova, erro=aliquotas[c].erro, substituta=k.cclasstrib)
            continue
        n = nominais[c.ano]
        aliquotas[c] = AliquotaEfetiva(Decimal(str(n["cbs"])), Decimal(str(n["ibsEstadual"])),
                                       Decimal(str(n["ibsMunicipal"])), ZERO,
                                       memoria="alíquotas nominais (tributação integral, sem IS): a calculadora "
                                               "recusou o NCM", erro=aliquotas[c].erro,
                                       substituta=CLASSIFICACAO_PADRAO[1])


def _icms_total(i: Item) -> Decimal:
    return i.v_icms + i.v_fcp + i.v_icms_st + i.v_fcp_st


def _icms_creditavel(i: Item, fornecedor: Participante) -> Decimal:
    """ICMS da compra que o adquirente credita. Compra com ICMS-ST não dá crédito: o imposto da cadeia já foi cobrado
    e o substituído revende sem débito (nem do ICMS próprio do fornecedor, nem do ST)."""
    if i.v_icms_st > 0 or i.icms_cst in CST_ICMS_COM_ST:
        return ZERO
    return i.v_cred_icms_sn if fornecedor.regime in ("simples", "mei") else i.v_icms + i.v_fcp


def _creditos_atuais(i: Item, empresa: Empresa, fornecedor: Participante, p: Premissas,
                     icms: Decimal | None = None, pis_cofins: Decimal | None = None) -> Decimal:
    """`icms` e `pis_cofins`, quando informados, são os créditos que a empresa escriturou no SPED; sem eles vale a
    regra montada a partir do XML do fornecedor."""
    if empresa.regime == "simples":
        return ZERO
    icms = _icms_creditavel(i, fornecedor) if icms is None else icms
    ipi = i.v_ipi if p.industria else ZERO
    if empresa.regime == "presumido":
        return icms + ipi
    # Lucro real: PIS/COFINS não cumulativo sobre o custo de aquisição, sem o ICMS (Lei 14.592/2023).
    # Sem crédito em compra de pessoa física (art. 3º, § 3º), não sujeita à contribuição (CST 04 a 09) ou, para
    # revenda, de produto monofásico vendido pelo fabricante (CST 02 e 03).
    if pis_cofins is not None:
        return icms + ipi + pis_cofins
    if (i.pis_cst in CST_PIS_SEM_CREDITO or len(fornecedor.cnpj) != 14
            or (i.pis_cst in CST_PIS_MONOFASICO_FABRICANTE and not p.industria)):
        return icms + ipi
    base_pc = i.valor_operacao + (ZERO if p.industria else i.v_ipi) - i.v_icms
    return icms + ipi + (base_pc * PIS_COFINS_NAO_CUMULATIVO).quantize(Decimal("0.01"))


def taxa_por_dentro(i: Item, ano: int | None = None) -> Decimal:
    """Parte do preço de nota que é tributo embutido (ICMS, FCP, ISS; e PIS/COFINS hoje). ano=None: hoje."""
    if not i.valor_operacao:
        return ZERO
    if ano is None:
        return i.tributos_por_dentro / i.valor_operacao
    t = TRANSICAO[ano]
    return ((i.v_icms + i.v_fcp + i.v_issqn) * t.fator_icms_iss
            + (i.v_pis + i.v_cofins) * t.fator_pis_cofins) / i.valor_operacao


def escala_preco(i: Item, ano: int) -> Decimal:
    """Preço de nota no ano (mantido o valor líquido) / preço de nota de hoje.

    Ex.: em 2027 o PIS/COFINS sai do preço e só o ICMS continua embutido, então o mesmo valor líquido corresponde a
    um preço de nota menor. ICMS, FCP, ISS, ICMS-ST e IPI são proporcionais ao preço e acompanham essa razão.
    """
    if not i.valor_operacao:
        return Decimal(1)
    return i.valor_liquido / (1 - taxa_por_dentro(i, ano)) / i.valor_operacao


def _residuais(i: Item, ano: int) -> Decimal:
    """Tributos atuais que ainda existem no ano, recalculados sobre o preço de nota daquele ano."""
    t = TRANSICAO[ano]
    proporcionais = (_icms_total(i) + i.v_issqn) * t.fator_icms_iss + i.v_ipi * t.fator_ipi
    return proporcionais * escala_preco(i, ano) + (i.v_pis + i.v_cofins) * t.fator_pis_cofins


def _tributos_reforma(i: Item, ano: int, aliq: AliquotaEfetiva,
                      imposto_seletivo: Decimal = ZERO) -> tuple[Decimal, Decimal, Decimal]:
    """O IS integra a base da CBS/IBS (LC 214/2025): base = valor líquido + IS."""
    base = i.valor_liquido + imposto_seletivo
    cbs = (base * aliq.cbs / 100).quantize(Decimal("0.01"))
    ibs = (base * (aliq.ibs_uf + aliq.ibs_mun) / 100).quantize(Decimal("0.01"))
    residuais = _residuais(i, ano).quantize(Decimal("0.01"))
    return residuais + imposto_seletivo + cbs + ibs, cbs, ibs


def _tratamento_is(item: Item, ncms_is: set[str]) -> tuple[str, str]:
    """CST/cClassTrib do IS da operação: cobrado na venda de produção própria; já cobrado antes nas revendas."""
    if item.ncm not in ncms_is:
        return "", ""
    return ("000", "000001") if item.cfop[-3:] in CFOP_PRODUCAO_PROPRIA else ("200", "200007")


def _quantidade_is(item: Item, unidade_is: str) -> Decimal | None:
    if not unidade_is or item.unidade.upper() in UNIDADES_EQUIVALENTES_IS.get(unidade_is, {unidade_is}):
        return item.quantidade
    return None


def _valor_is(item: Item, aliq: AliquotaEfetiva, direcao: str, p: Premissas,
              avisos: set[str]) -> tuple[Decimal, str]:
    """Valor do IS que pesa nesta operação e o tratamento. Compra de fabricante: IS cobrado na própria nota
    (alíquotas oficiais). Compra de revendedor: IS cobrado antes e embutido no preço — estimado com a alíquota
    oficial sobre o preço do revendedor x repasse (premissa; limite superior com 100%)."""
    if aliq.is_pct or aliq.is_ad_rem:
        pct, ad_rem, fator, tratamento = aliq.is_pct, aliq.is_ad_rem, Decimal(1), "cobrado (fabricante)"
    elif direcao == "entrada" and (aliq.is_nominal_pct or aliq.is_ad_rem_nominal):
        pct, ad_rem = aliq.is_nominal_pct, aliq.is_ad_rem_nominal
        fator, tratamento = p.repasse_is_revendedor_pct / 100, "embutido (revendedor, estimado)"
    elif aliq.is_nominal_pct or aliq.is_ad_rem_nominal:
        return ZERO, "não incide (revenda)"
    else:
        return ZERO, ""
    valor = item.valor_liquido * pct / 100
    if ad_rem:
        qtd = _quantidade_is(item, aliq.is_unidade)
        if qtd is None:
            avisos.add(f"NCM {item.ncm}: parte ad rem do IS (R$ {ad_rem} por {aliq.is_unidade}) não incluída — a "
                       f"unidade da nota ({item.unidade}) não equivale à do IS.")
        else:
            valor += ad_rem * qtd
    return (valor * fator).quantize(Decimal("0.01")), tratamento


def _aviso_devolucoes(devolvido: dict[str, Decimal], validos: list[tuple]) -> list[str]:
    """Quanto as devoluções (fora da análise) representam das compras e das vendas analisadas."""
    movimento = {"entrada": ZERO, "saida": ZERO}
    for direcao, _, item, _ in validos:
        movimento[direcao] += item.valor_operacao
    partes, relevante = [], False
    # A devolução de compra é nota de saída e se compara às compras (entradas); a de venda, o contrário.
    for direcao, nome, base, sobre in (("saida", "de compra", "entrada", "compras"),
                                       ("entrada", "de venda", "saida", "vendas")):
        if not devolvido[direcao]:
            continue
        if movimento[base]:
            pct = devolvido[direcao] / movimento[base] * 100
            relevante |= pct >= DEVOLUCOES_RELEVANTES_PCT
            partes.append(f"{nome} R$ {_numero_br(devolvido[direcao])} ({_numero_br(pct, 1)}% das {sobre})")
        else:
            relevante = True
            partes.append(f"{nome} R$ {_numero_br(devolvido[direcao])} (sem {sobre} no período)")
    if not partes:
        return []
    texto = f"Devoluções {' e '.join(partes)} não foram abatidas."
    if relevante:
        texto += (f" Passam de {DEVOLUCOES_RELEVANTES_PCT}%: créditos e débitos ficam superestimados nessa proporção — "
                  f"descontar antes de decidir.")
    return [texto]


def analisar(empresa: Empresa, documentos: list[Documento], premissas: Premissas,
             calculadora: CalculadoraRTC,
             overrides: "dict[str, tuple[str, str]] | Classificacoes | None" = None,
             estabelecimentos: "set[str] | None" = None,
             creditos_escriturados: "dict[tuple[str, int], tuple] | None" = None) -> Analise:
    """`estabelecimentos`: CNPJs da mesma pessoa jurídica analisados como uma empresa só (visão do grupo). A nota
    vale para o estabelecimento que a emitiu ou recebeu; UF, município e regime continuam os de `empresa`.
    `creditos_escriturados`: {(chave, n_item): (icms | None, pis_cofins | None)} tomados do SPED
    (servicos.creditos_escriturados) — substituem a regra do XML no crédito de hoje e no ICMS residual da transição."""
    overrides = Classificacoes.de(overrides)
    if hasattr(calculadora, "versao"):
        calculadora.versao()  # confere antes de processar: sem calculadora não há análise (CalculadoraIndisponivel)
    alertas: list[str] = []
    ignorados = 0
    devolvido = {"entrada": ZERO, "saida": ZERO}   # devolução de venda recebida / de compra emitida
    validos: list[tuple[str, Documento, Item, Participante]] = []

    for doc in documentos:
        cnpj = empresa.cnpj
        if estabelecimentos:
            participantes = (doc.emitente.cnpj, doc.destinatario.cnpj if doc.destinatario else "")
            cnpj = next((c for c in participantes if c in estabelecimentos), cnpj)
        direcao = doc.direcao_para(cnpj)
        if direcao is None:
            alertas.append(f"NF {doc.numero} ({doc.arquivo}): CNPJ {cnpj} não é emitente nem destinatário — ignorada.")
            continue
        contraparte = doc.contraparte_para(cnpj)
        for item in doc.itens:
            if item.cfop[-3:] not in CFOP_ONEROSOS:
                ignorados += 1
                if item.cfop[-3:] in CFOP_DEVOLUCAO:
                    devolvido[direcao] += item.valor_operacao
                continue
            validos.append((direcao, doc, item, contraparte))

    do_xml = {(it.ibscbs.cclasstrib, it.ncm) for _, _, it, _ in validos
              if it.ibscbs and it.ibscbs.cclasstrib and not overrides.buscar(it)}
    incompativeis = xml_incompativeis(calculadora, do_xml)
    declaracoes = declaracoes_fornecedores((it for d, _, it, _ in validos if d == "entrada"), incompativeis)
    consenso = consenso_fornecedores(declaracoes)
    declarado = lambda it: consenso.get(it.chave) or _declarado_no_xml(it, incompativeis)   # noqa: E731
    sem_classificacao = {it.ncm for _, _, it, _ in validos if not overrides.buscar(it)
                         and (declarado(it) is None or declarado(it)[1] == CLASSIFICACAO_PADRAO[1])}
    anexos = anexos_por_ncm(calculadora, sem_classificacao)
    generico_no_anexo = {it.chave for _, _, it, _ in validos
                         if not overrides.buscar(it) and cede_ao_anexo(declarado(it), it.ncm, it.descricao, anexos)}
    if generico_no_anexo:
        alertas.append(f"{len(generico_no_anexo)} produto(s) que o fornecedor declara com tributação integral "
                       f"(000001, o padrão de quem ainda não classificou) têm NCM num anexo de redução da LC 214: "
                       f"usado o anexo. Confira na aba Classificação.")
    pendentes = [(d, doc, it, c, _classificar(it, overrides, anexos, incompativeis, consenso))
                 for d, doc, it, c in validos]
    recusados: dict[str, Decimal] = defaultdict(Decimal)    # NCM -> vendas sem o anexo por falta de descrição
    for d, _, it, _, cl in pendentes:
        if cl.origem == "padrao" and anexo_recusado(it.ncm, it.descricao, anexos):
            recusados[it.ncm] += it.valor_operacao if d == "saida" else ZERO
    if recusados:
        ncms = ", ".join(f"{n[:4]}.{n[4:6]}.{n[6:]}" for n in sorted(recusados, key=lambda n: -recusados[n])[:5])
        alertas.append(f"Produtos com NCM em que o anexo de redução só vale para um produto específico (NCM {ncms}; "
                       f"ex.: 2106.90.90 só fórmula infantil, 1905.90.90 só pão francês) e cuja descrição não confirma: "
                       f"mantida a tributação integral (R$ {_numero_br(sum(recusados.values()))} em vendas). Se algum "
                       f"se enquadrar, ajuste na aba Classificação.")
    divergentes = sum(1 for v in declaracoes.values() if len(v) > 1)
    if divergentes:
        alertas.append(f"{divergentes} produto(s) com cClassTrib diferente entre fornecedores: usado o de maior valor "
                       f"comprado, na compra e na venda. Confira a lista de conflitos na aba Classificação.")
    if incompativeis:
        afetados = [it for _, _, it, _, c in pendentes
                    if it.ibscbs and (it.ibscbs.cclasstrib, it.ncm) in incompativeis and c.origem != "manual"]
        exemplos = ", ".join(f"NCM {ncm} com {cct}" for cct, ncm in sorted(incompativeis, key=lambda p: p[1])[:6])
        alertas.append(f"{len(afetados)} item(ns) com cClassTrib do XML incompatível com o NCM ({len(incompativeis)} "
                       f"combinação(ões), recusadas pela calculadora oficial; ex.: {exemplos}): usada a classificação "
                       f"pelo anexo ou o padrão. Vale avisar o fornecedor — a nota dele está com a classificação errada.")

    ncms_is: set[str] = set()
    is_simulado = False
    if hasattr(calculadora, "imposto_seletivo"):
        for ncm in {it.ncm for _, _, it, _, _ in pendentes}:
            try:
                info = calculadora.imposto_seletivo(ncm)
                if info:
                    ncms_is.add(ncm)
                    is_simulado |= bool(info.get("simulado"))
            except CalculadoraIndisponivel:
                raise
            except Exception:  # noqa: BLE001 — resposta inesperada para este NCM; avisa
                alertas.append(f"Não foi possível verificar na calculadora se o NCM {ncm} tem Imposto Seletivo.")
    tratamento_is = {id(it): _tratamento_is(it, ncms_is) for _, _, it, _, _ in pendentes}
    chaves = {Chave(it.ncm, c.cst, c.cclasstrib, ano, *tratamento_is[id(it)])
              for _, _, it, _, c in pendentes for ano in premissas.anos}
    avisos_is: set[str] = set()
    nominais, origens = {}, {}
    for ano in premissas.anos:
        nominais[ano], origens[ano] = premissas.aliquotas_do_ano(ano, calculadora, CODIGO_UF.get(empresa.uf),
                                                                 empresa.cod_municipio)
    aliquotas = calculadora.aliquotas(chaves, nominais, empresa.uf, empresa.cod_municipio) if chaves else {}
    substituir_recusadas(aliquotas, calculadora, nominais, empresa, anexos)

    # Indicadores oficiais de cada classificação (calculadora): se o adquirente se credita da CBS e do IBS e se a
    # venda mantém ou anula o crédito da operação anterior. Sem resposta, vale a regra geral (crédito amplo).
    indicadores: dict[str, dict] = {}

    def indicador(cclasstrib: str) -> dict:
        if cclasstrib not in indicadores:
            try:
                indicadores[cclasstrib] = (calculadora.indicadores_classificacao(cclasstrib)
                                           if hasattr(calculadora, "indicadores_classificacao") else {})
            except (CalculadoraIndisponivel, ErroCalculadora):
                indicadores[cclasstrib] = {}
        return indicadores[cclasstrib]

    sem_credito: dict[str, Decimal] = defaultdict(Decimal)        # cClassTrib -> CBS/IBS sem crédito (último ano)
    anula_credito: dict[str, Decimal] = defaultdict(Decimal)      # cClassTrib -> venda que anula o crédito anterior
    resultados = []
    for direcao, doc, item, contraparte, classif in pendentes:
        r = ResultadoItem(direcao, doc, item, contraparte, classif, atual=ValoresCenario(ZERO))
        # a classificação com que o item foi calculado (a substituta, quando a calculadora recusou a informada)
        em_uso = (aliquotas[Chave(item.ncm, classif.cst, classif.cclasstrib, premissas.anos[-1],
                                  *tratamento_is[id(item)])].substituta or classif.cclasstrib)
        if direcao == "saida" and indicador(em_uso).get("creditoOperacaoAntecedente") == "Anulação":
            anula_credito[em_uso] += item.valor_liquido
        fornecedor_regular = contraparte.regime == "normal"
        escriturado = (creditos_escriturados or {}).get((doc.chave, item.n_item)) if direcao == "entrada" else None
        icms_hoje = escriturado[0] if escriturado and escriturado[0] is not None else _icms_creditavel(item, contraparte)

        if direcao == "saida" and empresa.regime == "simples":
            das = (item.valor_operacao * premissas.aliquota_das_pct / 100).quantize(Decimal("0.01"))
            r.atual = ValoresCenario(das)
        elif direcao == "saida":
            r.atual = ValoresCenario(item.tributos_por_dentro + item.tributos_por_fora)
        else:
            r.atual = ValoresCenario(item.tributos_por_dentro + item.tributos_por_fora,
                                     _creditos_atuais(item, empresa, contraparte, premissas, icms_hoje,
                                                      escriturado[1] if escriturado else None))

        for ano in premissas.anos:
            aliq = aliquotas[Chave(item.ncm, classif.cst, classif.cclasstrib, ano, *tratamento_is[id(item)])]
            r.aliquotas[ano] = aliq
            t = TRANSICAO[ano]
            valor_is, r.imposto_seletivo = _valor_is(item, aliq, direcao, premissas, avisos_is)
            if direcao == "saida" and empresa.regime == "simples":
                # Permanecendo no Simples, ICMS/PIS/COFINS dentro do DAS dão lugar a IBS/CBS dentro do DAS.
                r.anos[ano] = ValoresCenario(r.atual.tributos)
                continue
            if direcao == "entrada" and not fornecedor_regular:
                # Fornecedor do Simples/MEI continua recolhendo pelo DAS e o não contribuinte (produtor rural
                # pessoa física) não recolhe CBS/IBS: o preço não muda, mas o crédito do adquirente passa a ser só
                # a parcela de CBS/IBS do DAS ou o crédito presumido (premissas).
                tributos = _residuais(item, ano).quantize(Decimal("0.01")) + valor_is
                cred = ZERO
                if empresa.regime != "simples":
                    pct = {"simples": premissas.credito_fornecedor_simples_pct,
                           "mei": premissas.credito_fornecedor_mei_pct,
                           "nao_contribuinte": premissas.credito_presumido_nao_contribuinte_pct}[contraparte.regime]
                    icms_residual = (icms_hoje * t.fator_icms_iss
                                     * escala_preco(item, ano)).quantize(Decimal("0.01"))
                    cred = (item.valor_liquido * pct / 100).quantize(Decimal("0.01")) + icms_residual
                r.anos[ano] = ValoresCenario(tributos, cred, imposto_seletivo=valor_is)
                continue

            tributos, cbs, ibs = _tributos_reforma(item, ano, aliq, valor_is)
            cred = ZERO
            if direcao == "entrada" and empresa.regime != "simples":
                # Crédito amplo de CBS/IBS + ICMS residual da transição, menos o que a classificação oficial não deixa
                # o adquirente creditar.
                info = indicador(em_uso)
                cbs_cred = cbs if info.get("indicaApropriacaoCreditoAdquirenteCbs", True) or not cbs else ZERO
                ibs_cred = ibs if info.get("indicaApropriacaoCreditoAdquirenteIbs", True) or not ibs else ZERO
                if ano == premissas.anos[-1] and (cbs - cbs_cred) + (ibs - ibs_cred):
                    sem_credito[em_uso] += (cbs - cbs_cred) + (ibs - ibs_cred)
                cred = cbs_cred + ibs_cred + (icms_hoje * t.fator_icms_iss
                                              * escala_preco(item, ano)).quantize(Decimal("0.01"))
            r.anos[ano] = ValoresCenario(tributos, cred, cbs, ibs, valor_is)
        resultados.append(r)

    _alertas_gerais(resultados, empresa, alertas, ignorados)
    _alertas_indicadores(sem_credito, anula_credito, indicadores, premissas.anos[-1], alertas)
    alertas.extend(_aviso_devolucoes(devolvido, validos))
    _alertas_is(resultados, premissas, alertas, avisos_is, is_simulado)
    ident = calculadora.identificacao() if hasattr(calculadora, "identificacao") else {}
    usadas = {ano: {"aliquotas": nominais[ano], "origens": origens[ano]} for ano in premissas.anos}
    if any(o != "oficial" for u in usadas.values() for o in u["origens"].values()):
        ibs = premissas.ibs_uf_referencia + premissas.ibs_mun_referencia
        alertas.append(f"Alíquotas de CBS/IBS de 2027 em diante pelas premissas (a calculadora oficial só traz as de "
                       f"2026): CBS de referência {premissas.cbs_referencia}% (11,3% é a calculada pelo TCU, a confirmar "
                       f"pelo Senado até dezembro; em 2027-2028 a cobrada é 0,1 p.p. menor) e IBS {ibs}% (estimativa). "
                       f"Quando o Senado fixar, atualize as premissas.")
    return Analise(empresa, premissas, resultados, alertas, ignorados, ident, usadas,
                   imposto_seletivo_simulado=is_simulado)


def _alertas_is(resultados: list[ResultadoItem], p: Premissas, alertas: list[str], avisos: set[str],
                simulado: bool = False):
    com_is = [r for r in resultados if r.imposto_seletivo]
    if not com_is:
        return
    ncms = sorted({r.item.ncm for r in com_is})
    alertas.append(f"Imposto Seletivo em {len(com_is)} item(ns), NCM {', '.join(ncms[:12])}{'...' if len(ncms) > 12 else ''} "
                   + ("(alíquotas SIMULADAS pela calculadora oficial: a lei do Imposto Seletivo ainda não as fixou — "
                      "trate como estimativa). " if simulado else "(alíquotas oficiais da calculadora). ")
                   + "Na venda pela empresa o IS não incide; em compras de fabricante entra no custo sem crédito.")
    if any(r.imposto_seletivo.startswith("embutido") for r in com_is):
        alertas.append(f"Compras de revendedor de produtos com IS: o imposto foi cobrado no fabricante e está embutido no "
                       f"preço; estimado com a alíquota sobre o preço do revendedor x repasse de "
                       f"{p.repasse_is_revendedor_pct}% (premissa; 100% é o limite superior).")
    alertas.extend(sorted(avisos))


ALERTAS_RECUSADOS_MAX = 8   # NCMs/combinações citados um a um; o resto vai num resumo


def _ncm_br(ncm: str) -> str:
    return f"{ncm[:4]}.{ncm[4:6]}.{ncm[6:]}" if len(ncm) == 8 else ncm


def _alertas_recusados(resultados: list[ResultadoItem], alertas: list[str]):
    """Itens que a calculadora recusou, pelo tratamento que receberam no lugar (substituir_recusadas)."""
    grupos: dict[tuple[str, str, str, str], dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for r in resultados:
        a = next((a for a in r.aliquotas.values() if a.erro), None)
        if a is None:
            continue
        g = grupos[(r.item.ncm, r.classificacao.cclasstrib, re.sub(r" para a data \d{4}-\d{2}-\d{2}", "", a.erro),
                    a.substituta)]
        g["itens"] += 1
        g[r.direcao] += r.item.valor_liquido
        g["do_fornecedor"] += r.classificacao.origem == "fornecedor"
    if not grupos:
        return

    def valor(g) -> Decimal:
        return g["saida"] + g["entrada"]

    def movimento(g) -> str:
        partes = [f"R$ {_numero_br(g[d])} em {nome}" for d, nome in (("saida", "vendas"), ("entrada", "compras"))
                  if g[d]]
        return " e ".join(partes) or "R$ 0,00"

    extintos: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    sem_troca, trocados = [], []
    for k, g in grupos.items():
        ncm, _, erro, substituta = k
        if substituta and "NCM de código" in erro and "não encontrada" in erro:
            for campo, v in g.items():
                extintos[ncm][campo] += v
        elif substituta:
            trocados.append(k)
        else:
            sem_troca.append(k)

    ordem = sorted(extintos, key=lambda n: -valor(extintos[n]))
    for ncm in ordem[:ALERTAS_RECUSADOS_MAX]:
        g = extintos[ncm]
        alertas.append(f"NCM {ncm} não existe na tabela NCM vigente (código extinto ou desdobrado): {int(g['itens'])} "
                       f"item(ns), {movimento(g)}, calculados com tributação integral pelas alíquotas nominais (sem "
                       f"redução e sem IS). Corrija o NCM no cadastro do produto.")
    if len(ordem) > ALERTAS_RECUSADOS_MAX:
        resto = ordem[ALERTAS_RECUSADOS_MAX:]
        alertas.append(f"Mais {len(resto)} NCM(s) fora da tabela vigente, também com tributação integral "
                       f"({int(sum(extintos[n]['itens'] for n in resto))} item(ns); ex.: "
                       f"{', '.join(_ncm_br(n) for n in resto[:10])}). Corrija o NCM no cadastro.")

    if trocados:
        trocados.sort(key=lambda k: -valor(grupos[k]))
        total = defaultdict(Decimal)
        for k in trocados:
            for campo, v in grupos[k].items():
                total[campo] += v
        exemplos = "; ".join(f"NCM {_ncm_br(ncm)} com {cct} → {subst} ({movimento(grupos[(ncm, cct, e, subst)])})"
                             for ncm, cct, e, subst in trocados[:ALERTAS_RECUSADOS_MAX])
        causa = (" Na maior parte, é a classificação que o fornecedor declara para o EAN com o NCM dele, e a loja usa "
                 "outro NCM para o mesmo produto: confira o NCM na Revisão de cadastro."
                 if total["do_fornecedor"] * 2 > total["itens"] else "")
        alertas.append(f"A calculadora oficial recusou a classificação de {int(total['itens'])} item(ns) "
                       f"({movimento(total)}; ex.: {trocados[0][2][:160]}). Em vez de zerar a CBS/IBS, foram calculados "
                       f"pelo anexo de redução em que o NCM se enquadra ou, sem anexo, com tributação integral (000001). "
                       f"Maiores: {exemplos}.{causa} Ou ajuste a classificação na aba Classificação.")

    if sem_troca:
        sem_troca.sort(key=lambda k: -valor(grupos[k]))
        total = defaultdict(Decimal)
        for k in sem_troca:
            for campo, v in grupos[k].items():
                total[campo] += v
        alertas.append(f"Combustível monofásico recusado pela calculadora oficial em {int(total['itens'])} item(ns) "
                       f"({movimento(total)}; cClassTrib {', '.join(sorted({k[1] for k in sem_troca}))}, NCM "
                       f"{', '.join(_ncm_br(n) for n in dict.fromkeys(k[0] for k in sem_troca))}; "
                       f"{sem_troca[0][2][:160]}): CBS/IBS desses itens ficou zerado. No monofásico o imposto é cobrado "
                       f"uma vez só, por litro ou kg, no produtor ou importador: na revenda não há débito, e nas "
                       f"compras o crédito dele não está estimado nesta versão.")


def _alertas_gerais(resultados: list[ResultadoItem], empresa: Empresa, alertas: list[str], ignorados: int):
    padrao = {(r.item.codigo, r.item.ncm) for r in resultados if r.classificacao.origem == "padrao"}
    if padrao:
        alertas.append(f"{len(padrao)} produto(s) sem cClassTrib no XML nem classificação manual: assumida "
                       f"tributação integral (CST 000 / 000001). Revise na aba Classificação.")
    por_anexo = defaultdict(set)
    for r in resultados:
        if r.classificacao.origem == "anexo":
            por_anexo[r.classificacao.cclasstrib].add((r.item.codigo, r.item.ncm))
    if por_anexo:
        alertas.append(f"{sum(len(v) for v in por_anexo.values())} produto(s) classificado(s) pelo NCM nos anexos de "
                       f"redução da LC 214 (" + ", ".join(f"{cct}: {len(v)}" for cct, v in sorted(por_anexo.items()))
                       + "), conferido na calculadora oficial. Alguns itens dos anexos também exigem a descrição do "
                       "produto: confira na aba Classificação.")
    _alertas_recusados(resultados, alertas)
    mono = {r.item.ncm for r in resultados if r.classificacao.cclasstrib.startswith("62")
            and not any(a.erro for a in r.aliquotas.values())}      # os recusados já têm alerta próprio
    if mono:
        alertas.append(f"Itens com monofasia (combustíveis, NCM {', '.join(sorted(mono))}): cálculo ad rem não "
                       f"suportado nesta versão.")
    rurais = {r.contraparte.cnpj for r in resultados
              if r.direcao == "entrada" and r.contraparte.regime == "nao_contribuinte"}
    if rurais:
        alertas.append(f"Compras de {len(rurais)} fornecedor(es) não contribuinte(s) (ex.: produtor rural pessoa "
                       f"física): na reforma o crédito vem do crédito presumido informado nas premissas.")
    if ignorados:
        alertas.append(f"{ignorados} item(ns) com CFOP não oneroso (devolução, remessa, bonificação etc.) foram "
                       f"desconsiderados.")
    if empresa.regime == "simples":
        alertas.append("Empresa do Simples: saídas estimadas pela alíquota efetiva do DAS informada nas premissas. "
                       "A simulação de opção pelo regime regular de CBS/IBS fica na próxima fase.")
