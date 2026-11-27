"""Anulação do crédito das mercadorias perdidas (perdas de estoque do Flex)."""
import json
from datetime import date
from decimal import Decimal as D

from app import db, servicos
from app.engine import perdas as motor
from app.engine.cenarios import ValoresCenario
from app.ingest import perdas_flex
from app.ingest.perdas_flex import PerdaProduto


def test_faltas_liquidas_no_total_da_empresa():
    lista = [PerdaProduto("1", D("1000"), D("10"), D("100"), D("0")),     # falta 100
             PerdaProduto("2", D("1000"), D("0"), D("0"), D("60")),       # sobra 60: contagem trocada com o 1
             PerdaProduto("3", D("1000"), D("5"), D("20"), D("40"))]      # sobra maior que a falta: só a perda
    por = perdas_flex.perdido_por_produto(lista)
    assert sum(por.values()) == D("15") + D("20")      # faltas 120 − sobras 100 no total = 20, sem inflar
    assert por["1"] == D("10") + D("20") and por["2"] == 0 and por["3"] == D("5")


class _Item:
    def __init__(self, chave, valor):
        self.chave, self.valor_liquido = chave, valor


class _Res:
    def __init__(self, direcao, chave, credito):
        self.direcao, self.item = direcao, _Item(chave, D("100"))
        self.atual = ValoresCenario(D("20"), credito)
        self.anos = {2027: ValoresCenario(D("22"), credito), 2033: ValoresCenario(D("28"), credito * 2)}


class _Analise:
    def __init__(self, itens):
        self.itens, self.alertas = itens, []
        self.premissas = type("P", (), {"anos": [2027, 2033]})()


def test_credito_das_compras_perdidas_e_anulado_na_proporcao():
    compra = _Res("entrada", "ean:7891000315507", D("10"))
    outra = _Res("entrada", "ean:7890000000017", D("10"))
    venda = _Res("saida", "ean:7891000315507", D("0"))
    a = _Analise([compra, outra, venda])
    lista = [PerdaProduto("11", D("1000"), D("50"), D("0"), D("0")),           # 5% do comprado
             PerdaProduto("12", D("0"), D("30"), D("0"), D("0"))]              # produção própria: sem compra
    resumo = motor.aplicar(a, lista, {"11": "7891000315507", "12": "7899999999994"})
    assert compra.atual.creditos == D("9.50") and compra.anos[2033].creditos == D("19.00")
    assert outra.atual.creditos == D("10")                                    # produto sem perda: intacto
    assert resumo.anulado == {"atual": D("0.50"), 2027: D("0.50"), 2033: D("1.00")}
    assert (resumo.produtos, resumo.perdido, resumo.sem_vinculo) == (1, D("50"), D("30"))
    assert "R$ 80,00 a custo" in a.alertas[0] and "R$ 30,00 de perdas" in a.alertas[0]


def test_importa_e_substitui(banco, tmp_path):
    arquivo = tmp_path / "perdas.json"
    arquivo.write_text(json.dumps({"rows": [{"cod": "011", "compras": "100", "perdas": "5", "faltas": "0",
                                             "sobras": "0", "pad": "x"}]}), encoding="utf-8")
    with db.sessao() as s:
        servicos.criar_empresa(s, "11222333000181", "LOJA", "real", "MG", 3103504)
        for _ in range(2):
            servicos.gravar_perdas_estoque(s, "11222333", perdas_flex.ler_resultados([arquivo]), date(2026, 1, 1),
                                           date(2026, 9, 30), "teste")
        reg = s.scalar(servicos.select(servicos.models.PerdasEstoque))
        assert [p.codigo for p in perdas_flex.de_json(reg.dados_gz)] == ["11"] and reg.fim == date(2026, 9, 30)
