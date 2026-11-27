"""Cliente da Calculadora de Tributos RTC (Receita Federal).

Contrato: POST {base}/calculadora/regime-geral (OperacaoInput -> ROCDomain), Swagger em
{base}/swagger-ui/index.html.

Como o cálculo de CBS/IBS ad valorem é linear na base, a calculadora é consultada uma vez por combinação
(NCM, CST, cClassTrib, ano) com base 1000 e o resultado vira uma alíquota efetiva aplicada a cada item.
Isso reduz milhares de itens a poucas dezenas de chamadas. Monofasia (combustíveis, ad rem) não é linear
e é sinalizada para tratamento à parte.
"""
from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

import httpx

from app.config import settings

BASE_REF = Decimal("1000")
LOTE = 50
PARALELO = 6


# Capítulos NCM alcançados pelo Imposto Seletivo (LC 214/2025): preparações e bebidas (21, 22), fumo (24),
# bens minerais (25 a 27), veículos, aeronaves e embarcações (87 a 89). Só esses são consultados na base oficial.
CAPITULOS_IS = {"21", "22", "24", "25", "26", "27", "87", "88", "89"}


@lru_cache
def _tabela_is() -> dict:
    return json.loads(Path(__file__).with_name("is_simulado.json").read_text(encoding="utf-8"))


def aliquotas_is_simuladas(ncm: str, data: str) -> tuple[dict, str]:
    """Alíquotas nominais do IS a informar à calculadora ({"adValorem": %, "adRem": R$ por unidade}) e a unidade do
    ad rem, pela tabela simulada da própria Receita (is_simulado.json; desde a 1.7 a base oficial não traz mais os
    valores e quem chama informa). Procura o NCM e, sem ele, a posição (4 dígitos)."""
    tabela, nominais, unidade = _tabela_is(), {}, ""
    for campo, chave in (("ad_valorem", "adValorem"), ("ad_rem", "adRem")):
        for inicio, fim, valor, *resto in tabela[campo].get(ncm) or tabela[campo].get(ncm[:4]) or []:
            if inicio <= data <= fim:
                nominais[chave] = valor
                unidade = resto[0] if resto else unidade
    return nominais, unidade


@dataclass(frozen=True)
class Chave:
    ncm: str
    cst: str
    cclasstrib: str
    ano: int
    is_cst: str = ""        # Imposto Seletivo: vazio quando o NCM não é tributado pelo IS
    is_cclasstrib: str = ""


@dataclass
class AliquotaEfetiva:
    cbs: Decimal          # % efetivo sobre a base da CBS/IBS (valor líquido + IS cobrado na operação)
    ibs_uf: Decimal
    ibs_mun: Decimal
    reducao_pct: Decimal  # % de redução aplicada pela classificação (0 = tributação integral)
    memoria: str = ""
    erro: str = ""
    # Quando a calculadora recusou a classificação ou o NCM (erro preenchido): o cClassTrib com que o item foi calculado
    # no lugar — o anexo de redução do NCM ou 000001, tributação integral (cenarios.substituir_recusadas).
    substituta: str = ""
    # Imposto Seletivo (alíquotas oficiais da base de regras)
    is_pct: Decimal = Decimal("0")          # ad valorem efetivamente cobrado nesta operação
    is_ad_rem: Decimal = Decimal("0")       # R$ por unidade do IS efetivamente cobrado nesta operação
    is_nominal_pct: Decimal = Decimal("0")  # alíquota ad valorem do produto (mesmo quando cobrada antes)
    is_ad_rem_nominal: Decimal = Decimal("0")
    is_unidade: str = ""

    @property
    def total(self) -> Decimal:
        return self.cbs + self.ibs_uf + self.ibs_mun


class ErroCalculadora(RuntimeError):
    pass


class CalculadoraIndisponivel(ErroCalculadora):
    """A calculadora não respondeu (fora do ar, porta fechada, tempo esgotado). Interrompe a análise: nunca se
    calcula com CBS/IBS zerado por falta de comunicação."""


def _dec(v) -> Decimal:
    return Decimal(str(v)) if v not in (None, "") else Decimal("0")


class CalculadoraRTC:
    def __init__(self, base_url: str | None = None, client: httpx.Client | None = None):
        self.base_url = (base_url or settings.calculadora_url).rstrip("/")
        self.http = client or httpx.Client(timeout=settings.calculadora_timeout)
        self._cache: dict[tuple, AliquotaEfetiva] = {}
        self._cache_dados: dict[tuple, object] = {}
        self._identificacao: dict = {}
        self._identificacao_em = 0.0

    def _dados_abertos(self, caminho: str, **params):
        try:
            r = self.http.get(f"{self.base_url}/calculadora/dados-abertos/{caminho}", params=params)
        except httpx.HTTPError as e:
            raise CalculadoraIndisponivel(f"calculadora indisponível em {self.base_url}: {e}") from e
        if r.status_code != 200:
            raise ErroCalculadora(f"HTTP {r.status_code} em {caminho}: {r.text[:200]}")
        return r.json()

    def versao(self) -> dict:
        return self._dados_abertos("versao")

    def ufs(self) -> list[dict]:
        """UFs da base oficial: [{sigla, nome, codigo}] (cadastro de estabelecimento; sem "EX", exterior)."""
        if "ufs" not in self._cache_dados:
            self._cache_dados["ufs"] = sorted((u for u in self._dados_abertos("ufs") if u["sigla"] != "EX"),
                                              key=lambda u: u["sigla"])
        return self._cache_dados["ufs"]

    def municipios(self, uf: str) -> list[dict]:
        """Municípios da UF na base oficial: [{codigo, nome}] — o código IBGE que a calculadora usa no IBS."""
        chave = ("municipios", uf.upper())
        if chave not in self._cache_dados:
            self._cache_dados[chave] = self._dados_abertos("ufs/municipios", siglaUf=uf.upper())
        return self._cache_dados[chave]

    def identificacao(self) -> dict:
        """Endereço e versão (aplicativo e base de regras) usados no cálculo, para registrar em cada análise.
        Consultada no máximo a cada 10 minutos; se a calculadora não responder, registra o erro."""
        agora = time.monotonic()
        if not self._identificacao or agora - self._identificacao_em > 600:
            try:
                v = self.versao()
                self._identificacao = {"url": self.base_url, "versao_app": v.get("versaoApp", ""),
                                       "versao_base": v.get("versaoDb", ""), "data_base": v.get("dataVersaoDb", ""),
                                       "ambiente": v.get("ambiente", "")}
            except ErroCalculadora as e:
                self._identificacao = {"url": self.base_url, "erro": str(e)}
            self._identificacao_em = agora
        return dict(self._identificacao)

    def aliquota_oficial(self, esfera: str, data: str, codigo: int | None = None) -> Decimal | None:
        """Alíquota vigente na base de regras da calculadora (esfera: uniao | uf | municipio), ou None se a Receita
        ainda não a publicou para a data. Usa a alíquota própria do ente quando houver; senão, a de referência."""
        rotas = {"uniao": ("aliquota-uniao", {}), "uf": ("aliquota-uf", {"codigoUf": codigo}),
                 "municipio": ("aliquota-municipio", {"codigoMunicipio": codigo})}
        caminho, params = rotas[esfera]
        chave = ("aliquota", esfera, codigo, data)
        if chave not in self._cache_dados:
            try:
                r = self.http.get(f"{self.base_url}/calculadora/dados-abertos/{caminho}", params={**params, "data": data})
            except httpx.HTTPError as e:
                raise CalculadoraIndisponivel(f"calculadora indisponível em {self.base_url}: {e}") from e
            if r.status_code == 404:
                self._cache_dados[chave] = None
            elif r.status_code != 200:
                raise ErroCalculadora(f"HTTP {r.status_code} em {caminho}: {r.text[:200]}")
            else:
                corpo = r.json()
                valor = corpo.get("aliquotaPropria", corpo.get("aliquotaReferencia"))
                self._cache_dados[chave] = Decimal(str(valor)) if valor is not None else None
        return self._cache_dados[chave]

    def imposto_seletivo(self, ncm: str, data: str = "2027-01-15") -> dict | None:
        """Dados do IS do NCM na base oficial (alíquotas, unidade), ou None se o NCM não é tributado pelo IS.
        "simulado": a calculadora avisa (cabeçalho x-warning-dados-simulados) que as alíquotas ainda não são as da lei."""
        if ncm[:2] not in CAPITULOS_IS:
            return None
        chave = ("is", ncm, data)
        if chave not in self._cache_dados:
            try:
                r = self.http.get(f"{self.base_url}/calculadora/dados-abertos/ncm", params={"ncm": ncm, "data": data})
            except httpx.HTTPError as e:
                raise CalculadoraIndisponivel(f"calculadora indisponível em {self.base_url}: {e}") from e
            info = r.json() if r.status_code == 200 else {}
            if info.get("tributadoPeloImpostoSeletivo"):
                info["simulado"] = r.headers.get("x-warning-dados-simulados") == "1"
            self._cache_dados[chave] = info if info.get("tributadoPeloImpostoSeletivo") else None
        return self._cache_dados[chave]

    def descricao_ncm(self, ncm: str, data: str | None = None) -> str | None:
        """Descrição oficial do NCM na data (do item mais específico ao capítulo: "Morangos"), "" se a base não traz
        descrição, ou None se o NCM não existe na tabela vigente."""
        data = data or time.strftime("%Y-%m-%d")
        chave = ("descricao_ncm", ncm, data)
        if chave not in self._cache_dados:
            try:
                r = self.http.get(f"{self.base_url}/calculadora/dados-abertos/ncm", params={"ncm": ncm, "data": data})
            except httpx.HTTPError as e:
                raise CalculadoraIndisponivel(f"calculadora indisponível em {self.base_url}: {e}") from e
            if r.status_code in (400, 404):
                self._cache_dados[chave] = None
            elif r.status_code != 200:
                raise ErroCalculadora(f"HTTP {r.status_code} em dados-abertos/ncm: {r.text[:200]}")
            else:
                info = r.json()
                partes = [re.sub(r"<[^>]+>", "", info[k]).strip() for k in ("posicao", "subposicao", "item", "subitem")
                          if info.get(k)]
                # o mais específico primeiro (o que distingue: "Milho doce", "Outros"), depois a posição
                self._cache_dados[chave] = (partes[-1] + (f" — {partes[0]}" if len(partes) > 1 else "")) if partes else ""
        return self._cache_dados[chave]

    def indicadores_classificacao(self, cclasstrib: str, data: str = "2027-01-01") -> dict:
        """Tratamento oficial da classificação na data: descrição, reduções e os indicadores de crédito
        (indicaApropriacaoCreditoAdquirenteCbs/Ibs, creditoOperacaoAntecedente: Manutenção ou Anulação, crédito
        presumido). Vazio se a calculadora não conhece a classificação."""
        chave = ("classtrib", cclasstrib, data)
        if chave not in self._cache_dados:
            try:
                r = self.http.get(f"{self.base_url}/calculadora/dados-abertos/classificacoes-tributarias/cbs-ibs/"
                                  f"class-trib/{cclasstrib}", params={"data": data})
            except httpx.HTTPError as e:
                raise CalculadoraIndisponivel(f"calculadora indisponível em {self.base_url}: {e}") from e
            if r.status_code not in (200, 400, 404):
                raise ErroCalculadora(f"HTTP {r.status_code} em class-trib/{cclasstrib}: {r.text[:200]}")
            self._cache_dados[chave] = r.json() if r.status_code == 200 else {}
        return self._cache_dados[chave]

    def fundamentacao(self, cst: str, cclasstrib: str, data: str = "2027-01-01") -> dict:
        """Fundamentação legal da classificação na LC 214/2025: textoCurto ("Art. 125"), texto e referenciaNormativa."""
        chave = ("fundamentacoes", data)
        if chave not in self._cache_dados:
            self._cache_dados[chave] = {(f["codigoSituacaoTributaria"], f["codigoClassificacaoTributaria"]): f
                                        for f in self._dados_abertos("fundamentacoes-legais", data=data)}
        return self._cache_dados[chave].get((cst, cclasstrib)) or {}

    def situacoes_tributarias(self, data: str = "2027-01-01") -> dict[str, dict]:
        """CST -> {descricao, classificacoes: {cClassTrib: descricao}} válidos para NF-e na data."""
        chave = ("situacoes", data)
        if chave not in self._cache_dados:
            lista = self._dados_abertos("situacoes-tributarias/cbs-ibs", siglaDfe="NFE", data=data)
            self._cache_dados[chave] = {
                s["codigo"]: {"descricao": s["descricao"],
                              "classificacoes": {c["codigo"]: c["descricao"] for c in s["classificacoesTributarias"]}}
                for s in lista}
        return self._cache_dados[chave]

    def ncm_aplicavel(self, cclasstrib: str, ncm: str, data: str = "2027-01-01") -> bool:
        chave = ("ncm", cclasstrib, ncm, data)
        if chave not in self._cache_dados:
            self._cache_dados[chave] = bool(self._dados_abertos(
                "classificacoes-tributarias/ncm-aplicavel", cClassTrib=cclasstrib, ncm=ncm,
                dataOcorrenciaFatoGerador=data).get("valido"))
        return self._cache_dados[chave]

    def aliquotas(self, chaves: set[Chave], nominais_por_ano: dict[int, dict[str, float]],
                  uf: str, municipio: int) -> dict[Chave, AliquotaEfetiva]:
        # O resultado depende das alíquotas nominais informadas: elas entram na chave do cache, senão empresas com
        # premissas (ou alíquotas municipais) diferentes receberiam o cálculo umas das outras.
        def k(c: Chave) -> tuple:
            return c, tuple(sorted(nominais_por_ano[c.ano].items()))

        faltantes = sorted((c for c in chaves if k(c) not in self._cache),
                           key=lambda c: (c.ano, c.ncm, c.cst, c.cclasstrib))
        por_ano: dict[int, list[Chave]] = {}
        for c in faltantes:
            por_ano.setdefault(c.ano, []).append(c)
        lotes = [(lista[i:i + LOTE], ano) for ano, lista in por_ano.items() for i in range(0, len(lista), LOTE)]
        if len(lotes) <= 1:
            for lote, ano in lotes:
                self._consultar_lote(lote, ano, nominais_por_ano[ano], uf, municipio)
        else:
            # Lotes independentes em paralelo (a calculadora atende várias requisições ao mesmo tempo).
            with ThreadPoolExecutor(max_workers=PARALELO) as pool:
                for _ in pool.map(lambda la: self._consultar_lote(la[0], la[1], nominais_por_ano[la[1]], uf, municipio),
                                  lotes):
                    pass
        return {c: self._cache[k(c)] for c in chaves}

    def _consultar_lote(self, lote: list[Chave], ano: int, nominais: dict, uf: str, municipio: int):
        assinatura = tuple(sorted(nominais.items()))
        try:
            resultado = self._regime_geral(lote, ano, nominais, uf, municipio)
            for chave, obj in zip(lote, resultado):
                self._cache[(chave, assinatura)] = obj
        except CalculadoraIndisponivel:
            raise
        except ErroCalculadora as e:
            if len(lote) == 1:
                self._cache[(lote[0], assinatura)] = AliquotaEfetiva(Decimal(0), Decimal(0), Decimal(0), Decimal(0),
                                                                     erro=str(e))
                return
            # Um item inválido derruba o lote inteiro: divide ao meio até isolar os recusados (poucas chamadas a mais,
            # em vez de refazer item a item — importante com NCMs antigos que deixaram de existir).
            meio = len(lote) // 2
            self._consultar_lote(lote[:meio], ano, nominais, uf, municipio)
            self._consultar_lote(lote[meio:], ano, nominais, uf, municipio)

    def _regime_geral(self, lote: list[Chave], ano: int, nominais: dict, uf: str, municipio: int):
        payload = {
            "id": f"rtp-{ano}",
            "versao": "0.0.1",
            "dhFatoGerador": f"{ano}-01-15T12:00:00-03:00",
            "municipio": municipio,
            "uf": uf,
            "tpDoc": 55,
            "itens": [self._item(n, c, nominais) for n, c in enumerate(lote, start=1)],
        }
        try:
            r = self.http.post(f"{self.base_url}/calculadora/regime-geral", json=payload)
        except httpx.HTTPError as e:
            raise CalculadoraIndisponivel(f"calculadora indisponível em {self.base_url}: {e}") from e
        if r.status_code >= 500:
            raise CalculadoraIndisponivel(f"calculadora com erro interno (HTTP {r.status_code}) em {self.base_url}")
        if r.status_code != 200:
            try:
                detalhe = r.json().get("detail") or r.text
            except ValueError:
                detalhe = r.text
            raise ErroCalculadora(f"HTTP {r.status_code}: {str(detalhe)[:300]}")

        objetos = {o["nObj"]: o for o in r.json().get("objetos", [])}
        saida = []
        for n, chave in enumerate(lote, start=1):
            trib = (objetos.get(n) or {}).get("tribCalc") or {}
            g = (trib.get("IBSCBS") or {}).get("gIBSCBS") or {}
            cbs, uf_, mun = g.get("gCBS") or {}, g.get("gIBSUF") or {}, g.get("gIBSMun") or {}
            red = (cbs.get("gRed") or {}).get("pRedAliq")
            base = _dec(g.get("vBC")) or BASE_REF   # com IS cobrado, a base da CBS/IBS inclui o IS
            efetiva = AliquotaEfetiva(
                cbs=_dec(cbs.get("vCBS")) / base * 100,
                ibs_uf=_dec(uf_.get("vIBSUF")) / base * 100,
                ibs_mun=_dec(mun.get("vIBSMun")) / base * 100,
                reducao_pct=_dec(red),
                memoria=cbs.get("memoriaCalculo", ""),
            )
            seletivo = trib.get("IS") or {}
            if seletivo:
                nominal, ad_rem = _dec(seletivo.get("pIS")), _dec(seletivo.get("adRemIS"))
                cobrado = _dec(seletivo.get("vIS")) > 0
                efetiva.is_nominal_pct, efetiva.is_ad_rem_nominal = nominal, ad_rem
                efetiva.is_pct = nominal if cobrado else Decimal("0")
                efetiva.is_ad_rem = ad_rem if cobrado else Decimal("0")
                efetiva.is_unidade = seletivo.get("uTrib", "")
            saida.append(efetiva)
        return saida

    def _item(self, n: int, c: Chave, nominais: dict) -> dict:
        item = {"numero": n, "ncm": c.ncm, "cst": c.cst, "cClassTrib": c.cclasstrib, "quantidade": 1,
                "unidade": "UN", "aliquotasNominais": nominais}
        if c.is_cst:
            # Base do IS = R$ 1.000 e 1 unidade do IS: separa a parte ad valorem (%) da ad rem (R$ por unidade).
            info = self.imposto_seletivo(c.ncm) or {}
            nominais_is, unidade_ad_rem = aliquotas_is_simuladas(c.ncm, f"{c.ano}-01-15")
            if nominais_is:
                item["aliquotasNominais"] = {**nominais, "impostoSeletivo": nominais_is}
            unidade = unidade_ad_rem or info.get("unidade") or "UN"
            item.update(unidade=unidade, impostoSeletivo={"cst": c.is_cst, "cClassTrib": c.is_cclasstrib,
                                                          "baseCalculo": float(BASE_REF), "quantidade": 1,
                                                          "unidade": unidade})
        else:
            item["baseCalculo"] = float(BASE_REF)
        return item
