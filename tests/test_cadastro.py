"""Revisão de cadastro: código de tributação do Flex × NCM do produto."""
import json
from datetime import date
from decimal import Decimal as D

import pytest

from app import db, servicos
from app.ingest import cadastro_flex
from app.relatorios import cadastro
from tests.conftest import cliente_logado

RAIZ = "11222333"


def _trib(codigo, cst_icms, aliq, cst_pis, **extra):
    return {"trib_codigo": codigo, "trib_descricao": "Grade Saida", "simbolo": "ST" if cst_icms == "060" else aliq,
            "cst_icms": cst_icms, "aliq_icms": aliq, "red_bc": "0", "cst_pis": cst_pis, "cst_cofins": None, **extra}


def _prod(codigo, ncm, trib, descricao="PRODUTO"):
    return {"codigo": codigo, "descricao": descricao, "ncm": ncm, "trib": trib, "trbs": "000001", "grupo": "Grupo",
            "status": "N"}


def _cadastro():
    tributacao = [_trib("19053100-00", "000", "18.00000", "01"), _trib("19059090-00", "060", "0", "01"),
                  _trib("21069090-00", "000", "18.00000", "01"), _trib("90018", "000", "18.00000", "01"),
                  _trib("02013000-00", "040", "0", "01"), _trib("02071400-01", "060", "0", "06"),
                  _trib("22030000-00", "060", "0", "04", fim="2020-12-31"),          # linha vencida
                  _trib("22030000-00", "060", "0", "06")]
    produtos = [_prod(1, "19053100", "19053100-00", "BISCOITO CERTO"),
                _prod(2, "1905.31.00", "19059090-00", "BISCOITO COM CODIGO DE PAO"),      # NCM com pontos
                _prod(3, "21069090", "90018", "BOLO DA INDUSTRIA"),                     # fora do padrão, mesma venda
                _prod(4, "22021000", "19053100-00", "REFRIGERANTE"),                    # NCM sem código próprio
                _prod(5, "02013000", "02013000-00", "CARNE"),                           # PIS 01 x tabela 06
                _prod(6, "22030000", "22030000-00", "CERVEJA"),                         # vale a linha vigente (06)
                _prod(7, "02071429", "02071400-01", "COXA"),                            # código do grupo 0207.14
                _prod(8, "02071422", "19053100-00", "FILE DE PEITO")]                   # compara com o do grupo
    ncm_pis = [{"ncm_pis": "2013000", "natureza": "121", "cst_saida": "06"},
               {"ncm_pis": "22030000", "natureza": "918", "cst_saida": "06"},
               {"ncm_pis": "22030000", "natureza": "001", "cst_saida": "04"}]
    return cadastro_flex.montar(produtos, tributacao, ncm_pis)


def test_situacoes_da_revisao():
    r = cadastro.revisar(_cadastro(), {"2": D("100"), "3": D("50"), "5": D("500")}, hoje=date(2026, 11, 3))
    por_codigo = {l.codigo: l for l in r.linhas}
    assert set(por_codigo) == {"2", "3", "4", "5", "8"}             # 1, 6 e 7 estão certos
    assert por_codigo["2"].situacao == "tratamento" and por_codigo["2"].ncm_do_codigo == "19059090"
    assert "ICMS ST (CST 060)" in por_codigo["2"].tributacao_atual
    assert por_codigo["2"].codigos_do_ncm[0][0] == "19053100-00" and "ICMS 18%" in por_codigo["2"].codigos_do_ncm[0][1]
    assert por_codigo["3"].situacao == "codigo_proprio" and por_codigo["3"].fora_do_padrao
    assert por_codigo["3"].codigos_do_ncm[0][0] == "21069090-00"
    assert por_codigo["8"].situacao == "tratamento" and [c for c, _ in por_codigo["8"].codigos_do_ncm] == ["02071400-01"]
    assert por_codigo["4"].situacao == "sem_codigo" and por_codigo["4"].codigos_do_ncm == []
    assert por_codigo["5"].situacao == "pis_ncm" and por_codigo["5"].pis_esperado == "06 (alíq. zero)"
    assert [l.codigo for l in r.linhas] == ["5", "2", "3", "8", "4"]  # maior venda primeiro; sem venda, por gravidade
    assert r.ativos == 8 and r.venda_total == D("650")
    assert r.por_situacao["tratamento"] == (2, 1, D("100")) and r.por_situacao["sem_codigo"] == (1, 0, D("0"))


def test_resultados_das_consultas_e_ida_e_volta(tmp_path):
    c = _cadastro()
    arquivos = []
    for nome, linhas in (("p.json", [_prod(9, "19053100", "19053100-00")]),
                         ("t.json", [_trib("19053100-00", "000", "18", "01")]),
                         ("n.json", [{"ncm_pis": "2013000", "natureza": "121", "cst_saida": "06", "pad": "xx"}])):
        (tmp_path / nome).write_text(json.dumps({"rows": linhas}), encoding="utf-8")
        arquivos.append(tmp_path / nome)
    lido = cadastro_flex.ler_resultados(arquivos)
    assert [p.codigo for p in lido.produtos] == ["9"] and lido.ncm_pis == {"02013000": [["121", "06"]]}
    (tmp_path / "cortado.json").write_text(json.dumps({"truncated": True, "rows": [_prod(1, "1", "1")]}), encoding="utf-8")
    with pytest.raises(ValueError, match="cortado"):
        cadastro_flex.ler_resultados([tmp_path / "cortado.json"])
    volta = cadastro_flex.CadastroFlex.de_json(c.para_json())
    assert volta.produtos == c.produtos and volta.tributacao == c.tributacao and volta.ncm_pis == c.ncm_pis
    with pytest.raises(ValueError, match="UF"):
        cadastro_flex.consulta_tributacao("M'G")


def test_tela_e_excel_da_revisao(banco):
    with db.sessao() as s:
        servicos.criar_empresa(s, f"{RAIZ}000181", "LOJA", "real", "MG", 3103504)
    c = cliente_logado("consulta", [RAIZ])
    assert "ainda não importado" in c.get(f"/grupos/{RAIZ}/cadastro").text
    with db.sessao() as s:
        servicos.gravar_cadastro_flex(s, RAIZ, _cadastro(), "teste")
    pagina = c.get(f"/grupos/{RAIZ}/cadastro?sem_venda=1").text
    assert "BISCOITO COM CODIGO DE PAO" in pagina and "BISCOITO CERTO" not in pagina
    assert "Revisão de cadastro" in pagina
    so_grave = c.get(f"/grupos/{RAIZ}/cadastro?situacao=tratamento&sem_venda=1").text
    assert "BISCOITO COM CODIGO DE PAO" in so_grave and "REFRIGERANTE" not in so_grave
    assert "BISCOITO COM CODIGO DE PAO" not in c.get(f"/grupos/{RAIZ}/cadastro").text      # sem venda, fora do padrão
    r = c.get(f"/grupos/{RAIZ}/cadastro.xlsx?sem_venda=1")
    assert r.status_code == 200 and r.content[:2] == b"PK"
    assert c.post(f"/grupos/{RAIZ}/cadastro/atualizar").status_code == 403            # consulta não atualiza


def test_atualizar_sem_conexao_avisa(banco, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "flex_erp_url", "")
    with db.sessao() as s:
        servicos.criar_empresa(s, f"{RAIZ}000181", "LOJA", "real", "MG", 3103504)
    c = cliente_logado("admin")
    r = c.post(f"/grupos/{RAIZ}/cadastro/atualizar")
    assert r.status_code == 200 and "ainda não está configurada" in r.text
    assert c.get("/grupos/99999999/cadastro").status_code == 404
