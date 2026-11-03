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
                  _trib("02071400-02", "000", "18.00000", "01"),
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
    assert por_codigo["8"].situacao == "mesmo_tratamento"                  # 02071400-02 dá a mesma venda
    assert [c for c, _ in por_codigo["8"].codigos_do_ncm] == ["02071400-01", "02071400-02"]
    assert por_codigo["4"].situacao == "sem_codigo" and por_codigo["4"].codigos_do_ncm == []
    assert por_codigo["5"].situacao == "pis_ncm" and por_codigo["5"].pis_esperado == "06 (alíq. zero)"
    assert [l.codigo for l in r.linhas] == ["5", "2", "3", "4", "8"]  # maior venda primeiro; sem venda, por gravidade
    assert r.ativos == 8 and r.venda_total == D("650")
    assert r.por_situacao["tratamento"] == (1, 1, D("100")) and r.por_situacao["sem_codigo"] == (1, 0, D("0"))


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


def _evidencias():
    e = cadastro.Evidencias()
    for nota in ("n1", "n2"):
        e.adicionar("7890000000017", "19059090", D("10"), "99888777000100", nota)    # produto 2: NCM do código
        e.adicionar("7890000000024", "02071422", D("10"), "99888777000100", nota)    # produto 8: NCM do produto
    e.adicionar("7890000000031", "21069090", D("10"), "99888777000100", "n3")        # produto 4: terceiro NCM, 1 nota
    for nota in ("n4", "n5"):
        e.adicionar("7890000000048", "22030000", D("10"), "99888777000100", nota)    # produto 9: NCM do produto
    return e


def _com_eans(c):
    eans = {"2": "7890000000017", "8": "7890000000024", "4": "7890000000031", "9": "7890000000048"}
    c.produtos.append(cadastro_flex.ProdutoFlex("9", "CHOPP COM CODIGO DE BISCOITO", "22030000", "19053100-00"))
    for p in c.produtos:
        p.ean = eans.get(p.codigo, "")
    return c


def test_avaliacao_previa_pelos_fornecedores():
    r = cadastro.revisar(_com_eans(_cadastro()), {}, hoje=date(2026, 11, 3), evidencias=_evidencias())
    por_codigo = {l.codigo: l for l in r.linhas}
    s2 = por_codigo["2"].sugestao                       # fornecedores = NCM do código: o NCM do produto está errado
    assert (s2.ncm, s2.trib, s2.confianca) == ("19059090", "19059090-00", "alta")
    assert por_codigo["2"].fornecedores.startswith("1905.90.90 em 2 nota(s) de 1 fornecedor(es)")
    s8 = por_codigo["8"].sugestao                       # fornecedores = NCM do produto: o código está errado; a
    assert (s8.ncm, s8.trib, s8.confianca) == ("02071422", "02071400-02", "alta")    # variação de mesma tributação
    s9 = por_codigo["9"].sugestao                       # nenhum código do NCM com a tributação de hoje: média
    assert (s9.ncm, s9.trib, s9.confianca) == ("22030000", "22030000-00", "media") and "muda o imposto" in s9.motivo
    s4 = por_codigo["4"].sugestao                       # terceiro NCM, uma nota só: confiança média, os dois mudam
    assert (s4.ncm, s4.trib, s4.confianca) == ("21069090", "21069090-00", "media")
    assert por_codigo["4"].corrige(s4.ncm, s4.trib) == "os dois"
    assert por_codigo["3"].sugestao is None             # código próprio sem compras: decide quem conhece o produto


def test_avaliacao_pelo_grupo_e_pela_tabela_oficial():
    produtos = [_prod(10 + i, "04032000", "04032000-00", "IOGURTE") for i in range(5)]
    produtos += [_prod(30 + i, "07104000", "07104000-00", "MILHO CONGELADO") for i in range(2)]
    produtos.append(_prod(32, "07099919", "07104000-00", "MILHO FRESCO"))                # grupo pequeno: não opina
    produtos.append(_prod(20, "04031000", "04032000-00", "IOGURTE COM NCM ERRADO"))
    produtos.append(_prod(21, "99999999", "04032000-00", "NCM INEXISTENTE"))
    for p in produtos:
        p["grupo"] = "Milho" if p["codigo"] >= 30 else "Iogurte" if p["codigo"] != 21 else "Outro"
    c = cadastro_flex.montar(produtos, [_trib("04032000-00", "060", "0", "06"), _trib("07104000-00", "060", "0", "06")], [])
    r = cadastro.revisar(c, {}, hoje=date(2026, 11, 3))
    por_codigo = {l.codigo: l for l in r.linhas}
    s = por_codigo["20"].sugestao
    assert (s.ncm, s.confianca) == ("04032000", "media") and "5 de 5 produtos" in s.motivo
    assert por_codigo["21"].sugestao is None and por_codigo["32"].sugestao is None
    cadastro.completar_pela_tabela(r.linhas, {"99999999": None, "04032000": "Iogurte"})
    assert por_codigo["21"].sugestao.ncm == "04032000" and "não existe" in por_codigo["21"].sugestao.motivo


def test_validacao_da_correcao():
    c = _cadastro()
    indice = cadastro.IndiceCodigos(c, date(2026, 11, 3))
    p = next(x for x in c.produtos if x.codigo == "2")
    existe = {"19053100": "Bolachas", "19059090": "Outros"}.get
    assert cadastro.validar_correcao(p, "19059090", "19059090-00", indice, existe) == ([], [])
    erros, _ = cadastro.validar_correcao(p, "1905", "19059090-00", indice, existe)
    assert "8 dígitos" in erros[0]
    erros, _ = cadastro.validar_correcao(p, "22029900", "19059090-00", indice, existe)
    assert "não existe na tabela" in erros[0]
    erros, _ = cadastro.validar_correcao(p, "19053100", "99999999-00", indice, existe)
    assert "não existe no Flex" in erros[0]
    erros, _ = cadastro.validar_correcao(p, "19053100", "19059090-00", indice, existe)
    assert "Nada mudou" in erros[0]
    _, avisos = cadastro.validar_correcao(p, "19053100", "21069090-00", indice, existe)
    assert "continua divergente" in avisos[0]
    _, avisos = cadastro.validar_correcao(p, "19059090", "19059090-00", indice, None)
    assert "não conferido" in avisos[0]


def test_corrigir_e_gerar_o_excel_para_o_flex(banco, monkeypatch):
    from openpyxl import load_workbook

    from app.api import main

    with db.sessao() as s:
        servicos.criar_empresa(s, f"{RAIZ}000181", "LOJA", "real", "MG", 3103504)
        servicos.gravar_cadastro_flex(s, RAIZ, _com_eans(_cadastro()), "teste")
    main._CACHE_CADASTRO.clear()
    monkeypatch.setattr(main, "_evidencias", lambda raiz, empresas: _evidencias())
    c = cliente_logado("gestor", [RAIZ])
    pagina = c.get(f"/grupos/{RAIZ}/cadastro?sem_venda=1").text
    assert "Aceitar as 2 sugestões de confiança alta" in pagina and "Corrigir o NCM para" in pagina
    r = c.post(f"/grupos/{RAIZ}/cadastro/correcoes", data={"codigo": "4", "ncm": "2106.90.90", "trib": "21069090-00",
                                                          "motivo": "refrigerante é 2202", "volta": "sem_venda=1"},
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/grupos/{RAIZ}/cadastro?sem_venda=1#p4"
    erro = c.post(f"/grupos/{RAIZ}/cadastro/correcoes", data={"codigo": "3", "ncm": "21069090", "trib": "XYZ"})
    assert "não gravada" in erro.text and "não existe no Flex" in erro.text
    aceitas = c.post(f"/grupos/{RAIZ}/cadastro/correcoes/sugestoes", data={"sem_venda": "1"})
    assert "2 sugestão(ões) de confiança alta gravada(s)" in aceitas.text
    with db.sessao() as s:
        corr = servicos.correcoes_cadastro(s, RAIZ)
    assert set(corr) == {"2", "4", "8"} and corr["4"].ncm_antes == "22021000" and corr["2"].origem == "sugestão"
    planilha = load_workbook(__import__("io").BytesIO(c.get(f"/grupos/{RAIZ}/cadastro/correcoes.xlsx").content))
    linhas = sorted(planilha["Importar"].iter_rows(min_row=2, values_only=True))
    assert planilha["Importar"]["A1"].value == "Código interno"
    assert linhas == [(2, "19059090", "19059090-00"), (4, "21069090", "21069090-00"), (8, "02071422", "02071400-02")]
    assert planilha["Conferência"].max_row == 5
    c.post(f"/grupos/{RAIZ}/cadastro/correcoes/4/excluir")
    with db.sessao() as s:
        assert set(servicos.correcoes_cadastro(s, RAIZ)) == {"2", "8"}
    # o Flex aplicou a correção do produto 2: lido de novo, ela sai do Excel
    novo = _com_eans(_cadastro())
    next(p for p in novo.produtos if p.codigo == "2").ncm = "19059090"
    with db.sessao() as s:
        servicos.gravar_cadastro_flex(s, RAIZ, novo, "teste")
    planilha = load_workbook(__import__("io").BytesIO(c.get(f"/grupos/{RAIZ}/cadastro/correcoes.xlsx").content))
    assert [r[0] for r in planilha["Importar"].iter_rows(min_row=2, values_only=True)] == [8]
    consulta = cliente_logado("consulta", [RAIZ], email="c2@teste.com.br")
    assert consulta.post(f"/grupos/{RAIZ}/cadastro/correcoes", data={"codigo": "4", "ncm": "1", "trib": "1"}).status_code == 403
