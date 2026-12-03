import os
from decimal import Decimal as D

import pytest

from app.calculadora.client import AliquotaEfetiva, CalculadoraRTC, Chave
from app.engine.cenarios import Empresa, analisar
from app.engine.premissas import Premissas
from app.ingest.arquivos import ler_conteudos
from app.relatorios import negociacao
from tests.conftest import CNPJ_EMPRESA, FX, CalculadoraFake

REFRI = "22021000"


class CalculadoraComIS(CalculadoraFake):
    """Imita a calculadora para o IS: refrigerante 10% ad valorem; cigarro 13% + R$ 2,13 por VN."""

    def imposto_seletivo(self, ncm, data="2027-01-15"):
        if ncm == REFRI:
            return {"tributadoPeloImpostoSeletivo": True, "aliquotaAdValorem": 10.0, "unidade": None}
        if ncm == "24022000":
            return {"tributadoPeloImpostoSeletivo": True, "aliquotaAdValorem": 13.0, "aliquotaAdRem": 2.13, "unidade": "VN"}
        return None

    def aliquotas(self, chaves, nominais_por_ano, uf, municipio):
        out = super().aliquotas(chaves, nominais_por_ano, uf, municipio)
        for c, a in out.items():
            if c.is_cst:
                nominal, ad_rem = (D("13"), D("2.13")) if c.ncm == "24022000" else (D("10"), D("0"))
                cobrado = c.is_cst == "000"
                a.is_nominal_pct, a.is_ad_rem_nominal, a.is_unidade = nominal, ad_rem, "VN" if ad_rem else "UN"
                a.is_pct, a.is_ad_rem = (nominal, ad_rem) if cobrado else (D(0), D(0))
        return out


def _nota(origem: str, chave: str, cfop: str, ncm: str = REFRI, unidade: str = "UN") -> bytes:
    xml = (FX / "xml" / origem).read_text(encoding="utf-8")
    codigo = "NB-01" if "entrada" in origem else "V-NB01"
    return (xml.replace(xml[xml.index('Id="NFe') + 7: xml.index('Id="NFe') + 51], chave)
               .replace("<NCM>84713012</NCM><CFOP>5102</CFOP>", f"<NCM>{ncm}</NCM><CFOP>{cfop}</CFOP>")
               .replace("<NCM>84713012</NCM><CFOP>6102</CFOP>", f"<NCM>{ncm}</NCM><CFOP>{cfop}</CFOP>")
               .replace(f"<cProd>{codigo}</cProd>", f"<cProd>{codigo}-{cfop}</cProd>")
               .replace("<uCom>UN</uCom><qCom>1.0000</qCom><vProd>1000.00</vProd>",
                        f"<uCom>{unidade}</uCom><qCom>1.0000</qCom><vProd>1000.00</vProd>")).encode()


def _analise(calc, *notas):
    docs = ler_conteudos([(f"n{i}.xml", n) for i, n in enumerate(notas)]).documentos
    return analisar(Empresa(CNPJ_EMPRESA, "LOJA", "real", "SP", 3550308), docs, Premissas(anos=[2033]), calc)


def _itens(a, ncm=REFRI):
    return {(r.direcao, r.item.cfop): r for r in a.itens if r.item.ncm == ncm}


def test_refrigerante_fabricante_revendedor_e_venda():
    a = _analise(CalculadoraComIS(),
                 _nota("entrada_fornecedor_normal.xml", "3" * 44, "5401"),   # engarrafadora: produção própria
                 _nota("entrada_fornecedor_normal.xml", "4" * 44, "5405"),   # distribuidor: revenda com ST
                 _nota("saida_venda.xml", "5" * 44, "6405"))                 # venda do supermercado
    itens = _itens(a)
    fabricante, distribuidor, venda = itens[("entrada", "5401")], itens[("entrada", "5405")], itens[("saida", "6405")]

    v = fabricante.anos[2033]
    assert fabricante.imposto_seletivo == "cobrado (fabricante)"
    assert v.imposto_seletivo == D("74.42")                                 # 10% sobre 744,15
    assert v.cbs == ((D("744.15") + D("74.42")) * D("0.088")).quantize(D("0.01"))  # IS na base da CBS
    assert v.creditos == v.cbs + v.ibs                                       # IS não gera crédito
    assert v.custo_ou_receita(D("744.15")) == D("744.15") + D("74.42")

    assert distribuidor.imposto_seletivo == "embutido (revendedor, estimado)"
    assert distribuidor.anos[2033].imposto_seletivo == D("74.42")            # repasse padrão 100%

    assert venda.imposto_seletivo == "não incide (revenda)"
    assert venda.anos[2033].imposto_seletivo == D("0")
    assert venda.anos[2033].cbs == (D("1197.90") * D("0.088")).quantize(D("0.01"))
    assert any("Imposto Seletivo em 3 item(ns)" in t for t in a.alertas)
    assert any("repasse de 100%" in t for t in a.alertas)

    # nas telas de negociação o custo já inclui o IS (as duas compras são do mesmo fornecedor e do mesmo EAN)
    compra = next(c for c in negociacao.compras(a, 2033) if c.ncm == REFRI)
    assert compra.custo_ano == 2 * D("818.57") and compra.quantidade == 2
    assert compra.imposto_seletivo_ano == 2 * D("74.42")


def test_negociacao_deixa_o_is_a_parte():
    """Meta de preço de nota e "em jogo" não contam o IS (imposto novo sobre o produto, não tributo que sai do preço do
    fornecedor): a meta é a mesma da nota sem IS (notebook em test_negociacao, -21,05%) e o IS aparece à parte."""
    a = _analise(CalculadoraComIS(), _nota("entrada_fornecedor_normal.xml", "3" * 44, "5401"))
    c = next(c for c in negociacao.compras(a, 2033) if c.ncm == REFRI)
    # nota mantida em 1.000: valor líquido 1.000 em 2033, IS 10% = 100,01 (sobre 818,57 x 1.000 / 744,15)
    assert (c.custo_precos_hoje, c.imposto_seletivo_precos_hoje) == (D("1100.01"), D("100.01"))
    assert c.custo_atual == D("789.52") and c.variacao_custo == D("210.48")
    assert c.preco_nota_equilibrio_unit == D("789.5200") and c.variacao_preco_nota_equilibrio_pct == D("-21.05")
    assert c.custo_unit_precos_hoje == D("1100.0100")            # o custo do ano continua com o IS
    f = negociacao.fornecedores([c])[0]
    assert f.variacao_custo == D("210.48") and f.custo_precos_hoje_sem_is == D("1000.00")
    assert f.variacao_custo_pct == D("26.66")
    todos = negociacao.fornecedores(negociacao.compras(a, 2033))[0]     # a nota traz mais um produto, sem IS
    meta = negociacao.metas_por_ano(a, f.cnpj, D(12))[0]
    assert meta.variacao_custo_por_ano == (todos.variacao_custo * 12).quantize(D("0.01"))
    assert meta.imposto_seletivo_por_ano == D("1200.12")


def test_pauta_mostra_o_is_a_parte(banco, monkeypatch):
    from app import db, servicos
    from app.api import main
    from tests.conftest import cliente_logado

    monkeypatch.setattr(main, "calculadora", CalculadoraComIS())
    with db.sessao() as s:
        e = servicos.criar_empresa(s, CNPJ_EMPRESA, "LOJA", "real", "SP", 3550308)
        servicos.importar_arquivos(s, e, [("refri.xml", _nota("entrada_fornecedor_normal.xml", "3" * 44, "5401")),
                                          ("dist.xml", _nota("entrada_fornecedor_normal.xml", "4" * 44, "5405"))])
        id_ = e.id
    c = cliente_logado()
    pauta = c.get(f"/empresas/{id_}/fornecedores/44555666000177/pauta?ano=2033").text
    for trecho in ("À parte: Imposto Seletivo por ano", "Fora da meta e do", "limite máximo",
                   "Imposto Seletivo por ano (estimativa)"):
        assert trecho in pauta, trecho
    lista = c.get(f"/empresas/{id_}/fornecedores?ano=2033").text
    assert "IS por ano (estimativa)" in lista and "sem IS" in lista


def test_repasse_do_revendedor_e_premissa():
    p = Premissas(anos=[2033], repasse_is_revendedor_pct=D("50"))
    docs = ler_conteudos([("d.xml", _nota("entrada_fornecedor_normal.xml", "4" * 44, "5405"))]).documentos
    a = analisar(Empresa(CNPJ_EMPRESA, "LOJA", "real", "SP", 3550308), docs, p, CalculadoraComIS())
    assert _itens(a)[("entrada", "5405")].anos[2033].imposto_seletivo == D("37.21")


def test_cigarro_ad_rem_e_unidade_incompativel():
    a = _analise(CalculadoraComIS(),
                 _nota("entrada_fornecedor_normal.xml", "6" * 44, "5101", "24022000", "MC"),
                 _nota("entrada_fornecedor_normal.xml", "7" * 44, "5101", "24022000", "CX"))
    itens = {r.item.unidade: r for r in a.itens if r.item.ncm == "24022000"}
    assert itens["MC"].anos[2033].imposto_seletivo == (D("744.15") * D("0.13") + D("2.13")).quantize(D("0.01"))
    assert itens["CX"].anos[2033].imposto_seletivo == (D("744.15") * D("0.13")).quantize(D("0.01"))
    assert any("parte ad rem do IS" in t and "(CX)" in t for t in a.alertas)


def test_sem_is_nada_muda():
    a = _analise(CalculadoraComIS(), _nota("entrada_fornecedor_normal.xml", "8" * 44, "5102", "84713012"))
    r = a.itens[0]
    assert r.imposto_seletivo == "" and r.anos[2033].imposto_seletivo == D("0")


@pytest.mark.skipif(not os.getenv("RTP_TESTE_ONLINE"), reason="defina RTP_TESTE_ONLINE=1 para chamar a calculadora real")
def test_contrato_is_calculadora_real():
    calc = CalculadoraRTC()
    nominais = {2027: Premissas().aliquotas_nominais(2027)}
    fab, rev = Chave(REFRI, "000", "000001", 2027, "000", "000001"), Chave(REFRI, "000", "000001", 2027, "200", "200007")
    res = calc.aliquotas({fab, rev}, nominais, "SP", 3550308)
    assert res[fab].is_pct == D("10.00") and not res[fab].erro
    assert res[rev].is_pct == 0 and res[rev].is_nominal_pct == D("10.00")
    assert calc.imposto_seletivo(REFRI) and calc.imposto_seletivo("84713012") is None


def test_aliquota_simulada_do_is_e_avisada():
    """A calculadora oficial ainda devolve as alíquotas do IS como dados simulados: a análise não pode chamá-las de
    oficiais."""
    class ISSimulado(CalculadoraComIS):
        def imposto_seletivo(self, ncm, data="2027-01-15"):
            info = super().imposto_seletivo(ncm, data)
            return {**info, "simulado": True} if info else None

    nota = _nota("entrada_fornecedor_normal.xml", "3" * 44, "5401")
    oficial, simulado = _analise(CalculadoraComIS(), nota), _analise(ISSimulado(), nota)
    assert not oficial.imposto_seletivo_simulado and any("alíquotas oficiais" in t for t in oficial.alertas)
    assert simulado.imposto_seletivo_simulado
    assert any("SIMULADAS" in t for t in simulado.alertas) and not any("alíquotas oficiais" in t for t in simulado.alertas)


def test_aliquota_simulada_do_is_vai_na_chamada():
    """Desde a 1.7 a calculadora exige a alíquota do IS em aliquotasNominais: vai a da tabela simulada da Receita."""
    from app.calculadora.client import CalculadoraRTC, Chave, aliquotas_is_simuladas

    assert aliquotas_is_simuladas("22030000", "2027-01-15") == ({"adValorem": 3.0}, "")
    assert aliquotas_is_simuladas("22030000", "2033-01-15") == ({"adValorem": 20.0}, "")
    assert aliquotas_is_simuladas("24022000", "2033-01-15") == ({"adValorem": 29.0, "adRem": 2.13}, "VN")
    assert aliquotas_is_simuladas("19059090", "2027-01-15") == ({}, "")
    c = CalculadoraRTC("http://calculadora.teste/api")
    c.imposto_seletivo = lambda ncm: {"tributadoPeloImpostoSeletivo": True}
    item = c._item(1, Chave("24022000", "000", "000001", 2033, "000", "000001"), {"cbs": 11.3})
    assert item["aliquotasNominais"] == {"cbs": 11.3, "impostoSeletivo": {"adValorem": 29.0, "adRem": 2.13}}
    assert item["unidade"] == "VN" and item["impostoSeletivo"]["unidade"] == "VN"
