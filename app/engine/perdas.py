"""Anulação do crédito das mercadorias perdidas (perecimento, deterioração, roubo, furto ou extravio).

Na reforma é o cClassTrib 620007 da calculadora oficial ("Anulação" do crédito da operação antecedente); hoje, o
estorno do crédito de ICMS e de PIS/COFINS. A mesma proporção vale nos dois lados, então a comparação entre os anos
continua justa: para cada produto, a taxa de perda (perdido ÷ comprado, a custo, ingest/perdas_flex.py) tira essa
fração do crédito das compras do mesmo EAN, em todos os cenários. Perda de produto sem compra com EAN no período
(produção própria, hortifrúti sem código de barras) fica de fora e aparece no alerta.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from app.engine.cenarios import Analise, _numero_br
from app.ingest.perdas_flex import PerdaProduto, perdido_por_produto

ZERO = Decimal(0)


@dataclass
class ResumoPerdas:
    perdido: Decimal = ZERO                 # perdas (a custo) de produtos com compra vinculada pelo EAN
    sem_vinculo: Decimal = ZERO             # perdas de produtos sem compra com EAN na análise
    produtos: int = 0
    anulado: dict = field(default_factory=dict)     # "atual" ou ano -> crédito anulado


def taxas_por_ean(perdas: list[PerdaProduto], eans: dict[str, str]) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
    """(taxa de perda por chave ean:<EAN>, valor perdido por chave). Códigos com o mesmo EAN somam; a taxa vai de 0 a 1."""
    perdido: dict[str, Decimal] = {}
    comprado: dict[str, Decimal] = {}
    por_produto = perdido_por_produto(perdas)
    for p in perdas:
        ean = eans.get(p.codigo)
        if ean and por_produto[p.codigo] > 0:
            chave = f"ean:{ean}"
            perdido[chave] = perdido.get(chave, ZERO) + por_produto[p.codigo]
            comprado[chave] = comprado.get(chave, ZERO) + p.compras
    taxas = {k: min(v / comprado[k], Decimal(1)) for k, v in perdido.items() if comprado[k] > 0}
    return taxas, perdido


def aplicar(a: Analise, perdas: list[PerdaProduto], eans: dict[str, str]) -> ResumoPerdas:
    """Tira das compras da análise o crédito das mercadorias perdidas e registra o efeito nos alertas."""
    taxas, perdido_por_chave = taxas_por_ean(perdas, eans)
    resumo = ResumoPerdas(anulado={"atual": ZERO, **{ano: ZERO for ano in a.premissas.anos}})
    vinculadas = set()
    for r in a.itens:
        taxa = taxas.get(r.item.chave) if r.direcao == "entrada" else None
        if not taxa:
            continue
        vinculadas.add(r.item.chave)
        for cenario, v in (("atual", r.atual), *r.anos.items()):
            corte = (v.creditos * taxa).quantize(Decimal("0.01"))
            v.creditos -= corte
            resumo.anulado[cenario] += corte
    total = sum(perdido_por_produto(perdas).values(), ZERO)
    resumo.perdido = sum((perdido_por_chave[k] for k in vinculadas), ZERO)
    resumo.sem_vinculo = total - resumo.perdido
    resumo.produtos = len(vinculadas)
    if total:
        anos = [ano for ano in (2027, 2033) if ano in resumo.anulado]
        a.alertas.append(
            f"Perdas de estoque (perecimento, quebra, roubo, furto, extravio): R$ {_numero_br(total)} a custo no Flex; "
            f"o crédito dessas mercadorias é anulado (cClassTrib 620007 na reforma; estorno de ICMS e PIS/COFINS hoje). "
            f"Aplicado em {resumo.produtos} produto(s) com compra pelo EAN: crédito a menos de "
            f"R$ {_numero_br(resumo.anulado['atual'])} hoje"
            + "".join(f", R$ {_numero_br(resumo.anulado[ano])} em {ano}" for ano in anos)
            + (f". R$ {_numero_br(resumo.sem_vinculo)} de perdas de produtos sem compra com EAN no período (produção "
               f"própria, hortifrúti sem código de barras) ficaram de fora." if resumo.sem_vinculo else "."))
    return resumo
