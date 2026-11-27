"""Linha de comando.

  python -m app.cli empresa criar --cnpj 11222333000181 --nome "Loja" --regime real --uf SP --municipio 3550308
  python -m app.cli empresa listar
  python -m app.cli empresa excluir --cnpj 11222333000181 --confirmar 11222333000181   (apaga o estabelecimento e os dados)
  python -m app.cli backup --destino E:/RTP/backup [--manter 7]      (cópia do banco, consistente com o servidor ligado)
  python -m app.cli revisao-classificacao --raiz 25735465 --saida relatorios/revisao.xlsx
  python -m app.cli importar-vendas-erp --cnpj 25735465000383 [--cupons cupons.json] vendas1.json [vendas2.json ...]
      (NFC-e da loja cujo PDV não grava XML, pela venda por produto do ERP; --consulta 003 2026-01-01 2026-05-31 mostra o SQL)
      (produtos por venda com a classificação usada; marca as presumidas para o fiscal confirmar)
  python -m app.cli usuarios criar --email admin@empresa.com.br --nome "Fulana" --papel admin   (senha pedida no terminal)
  python -m app.cli usuarios criar --email comprador@cliente.com.br --nome "Ciclano" --papel consulta --empresas 25735465
  python -m app.cli usuarios senha --email comprador@cliente.com.br      |      python -m app.cli usuarios listar
  python -m app.cli importar --cnpj 11222333000181 --xml C:/xmls/cliente
  python -m app.cli importar-flex --cnpj 11222333000181 --csv C:/xmlnfe.csv --inicio 2022-12-01 --fim 2022-12-31
  python -m app.cli importar-banco --cnpj 11222333000181 --inicio 2026-01 --fim 2026-09 [--unidade 001]
      (direto do banco do Flex, configurado no .env: NFC-e do PDV consolidadas por mês + NF-e do ERP)
  python -m app.cli flex-testar      (confere a conexão com o banco do Flex)
  python -m app.cli importar-json --cnpj 11222333000181 resultado1.json [resultado2.json ...]
      (resultados de consulta às tabelas xmlnfe do ERP e xmlpdv_MMAA do PDV do Flex)
  python -m app.cli certificado --cnpj 11222333000181 --pfx C:/certs/loja.pfx      (senha pedida no terminal)
  python -m app.cli dfe [--cnpj 11222333000181]                                     (ideal para o Agendador do Windows)
  python -m app.cli relatorio --cnpj 11222333000181 --inicio 2026-01-01 --fim 2026-06-30 --saida relatorios/loja.xlsx
  python -m app.cli exportar-xml --raiz 11222333 --destino E:/RTP/tenants [--inicio 2026-01-01] [--fim 2026-09-30]
      (pasta por tenant: um diretório por estabelecimento da raiz, com os XMLs por modelo, mês e entrada/saída)
  python -m app.cli importar-sped "F:/FISCAL/SPED FISCAL" "F:/FISCAL/SPED CONTRIBUICOES" [--desde 2026-01]
      (EFD ICMS/IPI e EFD-Contribuições: notas de entrada escrituradas e créditos tomados; escolhe pelo registro 0000)
  python -m app.cli apuracao credencial --cnpj ... --client-id ... [--ambiente prr|pro]   (secret pedido no terminal)
  python -m app.cli apuracao solicitar --cnpj ... --tipo debitos|creditos
  python -m app.cli apuracao verificar [--cnpj ...]
  python -m app.cli apuracao importar --cnpj ... --arquivo retorno.json
  python -m app.cli apuracao conciliar --cnpj ... [--pa-inicio 2026-01] [--pa-fim 2026-03] [--saida conciliacao.xlsx]
  python -m app.cli calculadora status | atualizar [--forcar] | iniciar | parar | fonte | executar
      (executar: roda a calculadora local no terminal atual, em primeiro plano)
  python -m app.cli analisar ...   (análise avulsa de uma pasta, sem gravar no banco)
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select

from app import db, models, servicos
from app.calculadora.client import CalculadoraRTC
from app.engine.cenarios import Analise, Empresa, analisar
from app.engine.premissas import TRANSICAO, Premissas
from app.ingest.arquivos import arquivos_do_caminho, ler_caminho, ler_classificacoes
from app.relatorios import agregacao
from app.relatorios.excel import exportar


def _anos(texto: str | None) -> list[int]:
    if not texto:
        return list(TRANSICAO)
    anos = [int(x) for x in texto.split(",")]
    invalidos = [x for x in anos if x not in TRANSICAO]
    if invalidos:
        sys.exit(f"Anos fora da transição simulável (2027-2033): {invalidos}")
    return anos


def _imprimir_resumo(analise: Analise, destino: Path):
    print("\nResumo (saldo a recolher = débitos nas saídas - créditos nas entradas):")
    for l in agregacao.resumo(analise):
        var = f"  ({l['diferenca_vs_atual']:+,.2f} vs atual)" if l["diferenca_vs_atual"] is not None else ""
        print(f"  {l['cenario']:>6}: débitos {l['debitos']:>14,.2f}  créditos {l['creditos']:>14,.2f}  "
              f"saldo {l['saldo_a_recolher']:>14,.2f}{var}")
    for t in analise.alertas:
        print("  ! " + t)
    print(f"\nCalculadora RTC: {analise.versao_calculadora}")
    print(f"Relatório: {exportar(analise, destino).resolve()}")


def _empresa(s, cnpj: str) -> models.Empresa:
    e = s.scalar(select(models.Empresa).where(models.Empresa.cnpj == servicos.so_digitos(cnpj)))
    if not e:
        sys.exit(f"Empresa {cnpj} não cadastrada. Use: python -m app.cli empresa criar ...")
    return e


def cmd_empresa(a):
    with db.sessao() as s:
        if a.acao == "criar":
            try:
                e = servicos.criar_empresa(s, a.cnpj, a.nome, a.regime, a.uf, a.municipio, a.industria)
            except ValueError as erro:
                sys.exit(str(erro))
            print(f"Empresa {e.cnpj} criada (id {e.id}).")
        elif a.acao == "excluir":
            from app.manutencao import excluir_estabelecimento

            e = _empresa(s, a.cnpj)
            if servicos.so_digitos(a.confirmar or "") != e.cnpj:
                sys.exit(f"Para apagar {e.nome} e todos os dados dele, repita o CNPJ em --confirmar {e.cnpj}.")
            nome = e.nome
            apagadas = excluir_estabelecimento(s, e)
            print(f"{nome} ({a.cnpj}) apagado: " + ", ".join(f"{k} {v}" for k, v in apagadas.items()))
        else:
            for e in s.scalars(select(models.Empresa).order_by(models.Empresa.nome)):
                cert = f"certificado até {e.certificado.validade:%d/%m/%Y}" if e.certificado else "sem certificado"
                print(f"{e.cnpj}  {e.nome:<40} {e.regime:<10} {e.uf}  {cert}")


def cmd_importar_vendas_erp(a):
    import json

    from app.ingest import erp_vendas

    if a.consulta:
        unidade, inicio, fim = a.consulta
        print(erp_vendas.CONSULTA.format(unidade=unidade, inicio=inicio, fim=fim))
        return
    cupons = {}
    if a.cupons:
        with open(a.cupons, encoding="utf-8") as f:
            cupons = {l["mes"]: (int(l["autorizados"]), int(l["cancelados"]), l["total"]) if l.get("total")
                      else (int(l["autorizados"]), int(l["cancelados"])) for l in json.load(f)["rows"]}
    with db.sessao() as s:
        servicos.importar_vendas_erp(s, _empresa(s, a.cnpj), a.arquivos, cupons)


def cmd_importar_nfce_pasta(a):
    import json

    ano, mes = a.mes
    cupons = None
    if a.cupons:
        with open(a.cupons, encoding="utf-8") as f:
            linha = next((l for l in json.load(f)["rows"] if l["mes"] == f"{ano}-{mes:02d}"), None)
        if linha is None:
            sys.exit(f"{a.cupons} não tem a linha do mês {ano}-{mes:02d}.")
        cupons = (int(linha["autorizados"]), int(linha["cancelados"]), *([linha["total"]] if linha.get("total") else []))
    with db.sessao() as s:
        try:
            servicos.importar_nfce_pasta(s, _empresa(s, a.cnpj), a.pasta, ano, mes, a.de, a.ate, a.erp, cupons,
                                         a.paralelo)
        except ValueError as erro:
            sys.exit(str(erro))


def cmd_importar_cadastro_flex(a):
    from app.config import settings
    from app.ingest import cadastro_flex
    from app.ingest.flex_banco import ErroFonte, FonteFlex

    raiz = servicos.so_digitos(a.raiz)[:8]
    with db.sessao() as s:
        empresas = servicos.estabelecimentos_da_raiz(s, raiz)
        if not empresas:
            sys.exit(f"Nenhuma empresa com a raiz {raiz}.")
        uf = a.uf or empresas[0].uf
    if a.consulta:
        print(f"-- 1. Produtos (em páginas: acrescente LIMIT {cadastro_flex.MAX_LINHAS_CONSULTA} OFFSET 0, "
              f"{cadastro_flex.MAX_LINHAS_CONSULTA}, ...)\n{cadastro_flex.PRODUTOS}\n")
        print(f"-- 2. Tributação da venda no PDV\n{cadastro_flex.consulta_tributacao(uf)}\n")
        print(f"-- 3. PIS/COFINS por NCM\n{cadastro_flex.NCM_PIS_COFINS}")
        return
    try:
        if a.arquivos:
            cadastro, origem = cadastro_flex.ler_resultados(a.arquivos), "arquivos"
        else:
            with FonteFlex(url_erp=settings.flex_erp_url) as fonte:
                cadastro, origem = cadastro_flex.ler_do_banco(fonte, uf), "banco"
    except (ValueError, ErroFonte) as erro:
        sys.exit(str(erro))
    with db.sessao() as s:
        servicos.gravar_cadastro_flex(s, raiz, cadastro, origem)
    print(f"Cadastro do Flex gravado: {len(cadastro.produtos)} produtos, {len(cadastro.tributacao)} códigos de "
          f"tributação com venda no PDV, {len(cadastro.ncm_pis)} NCMs na tabela de PIS/COFINS.")


def cmd_importar_perdas_flex(a):
    from app.config import settings
    from app.ingest import perdas_flex
    from app.ingest.cadastro_flex import MAX_LINHAS_CONSULTA
    from app.ingest.flex_banco import ErroFonte, FonteFlex

    raiz = servicos.so_digitos(a.raiz)[:8]
    inicio, fim = a.inicio.isoformat(), a.fim.isoformat()
    if a.consulta:
        print(f"-- Perdas por produto (em páginas: acrescente LIMIT {MAX_LINHAS_CONSULTA} OFFSET 0, ...)\n"
              f"{perdas_flex.CONSULTA.format(inicio=inicio, fim=fim)}")
        return
    try:
        if a.arquivos:
            perdas, origem = perdas_flex.ler_resultados(a.arquivos), "arquivos"
        else:
            with FonteFlex(url_erp=settings.flex_erp_url) as fonte:
                perdas, origem = perdas_flex.ler_do_banco(fonte, inicio, fim), "banco"
    except (ValueError, ErroFonte) as erro:
        sys.exit(str(erro))
    with db.sessao() as s:
        if not servicos.estabelecimentos_da_raiz(s, raiz):
            sys.exit(f"Nenhuma empresa com a raiz {raiz}.")
        servicos.gravar_perdas_estoque(s, raiz, perdas, a.inicio, a.fim, origem)
    total = sum(perdas_flex.perdido_por_produto(perdas).values())
    print(f"Perdas de {inicio} a {fim} gravadas: {len(perdas)} produtos, R$ {total:,.2f} a custo "
          f"(perdas emitidas + faltas líquidas de sobras).")


def cmd_revisao_classificacao(a):
    from app.relatorios import revisao

    with db.sessao() as s:
        empresas = servicos.estabelecimentos_da_raiz(s, a.raiz)
        if not empresas:
            sys.exit(f"Nenhuma empresa com a raiz {a.raiz}.")
        print(f"Montando a análise de {empresas[0].nome.strip()} ({len(empresas)} estabelecimento(s))...")
        analise = servicos.montar_analise_grupo(s, empresas, CalculadoraRTC())
    a.saida.parent.mkdir(parents=True, exist_ok=True)
    n = revisao.exportar(analise, a.saida, f"Revisão de classificação — {empresas[0].nome.strip()}")
    print(f"Planilha gravada em {a.saida}: {n} produto(s) a confirmar.")


def cmd_backup(a):
    from app.manutencao import fazer_backup

    try:
        arquivo = fazer_backup(a.destino, a.manter)
    except ValueError as erro:
        sys.exit(str(erro))
    print(f"Backup gravado em {arquivo} ({arquivo.stat().st_size / 1e6:.0f} MB).")


def cmd_migrar_banco(a):
    from app.config import settings
    from app.manutencao import ErroCopia, copiar_banco

    if not settings.database_url_destino:
        sys.exit("Defina RTP_DATABASE_URL_DESTINO no arquivo .env com o endereço do banco novo (vazio).")
    destino = settings.database_url_destino.split("@")[-1]                  # sem usuário e senha na tela
    print(f"Copiando o banco atual para {destino} ...")
    try:
        linhas = copiar_banco(settings.database_url, settings.database_url_destino, print)
    except ErroCopia as erro:
        sys.exit(str(erro))
    print(f"Pronto: {sum(linhas.values())} linha(s) em {len(linhas)} tabela(s), contagens conferidas. Para usar o "
          f"banco novo, troque RTP_DATABASE_URL no .env pelo endereço de RTP_DATABASE_URL_DESTINO.")


def cmd_importar(a):
    with db.sessao() as s:
        e = _empresa(s, a.cnpj)
        r = servicos.importar_arquivos(s, e, arquivos_do_caminho(a.xml))
    print(f"Novos: {r.novos} | completaram resumo: {r.atualizados} | já existentes: {r.ja_existentes} | "
          f"sem participação da empresa: {r.sem_participacao} | rejeitados: {len(r.rejeitados)}")
    for m in r.rejeitados[:10]:
        print("  -", m)


def _mes(texto: str) -> tuple[int, int]:
    ano, _, mes = texto.partition("-")
    if not (ano.isdigit() and mes.isdigit() and 1 <= int(mes) <= 12):
        raise argparse.ArgumentTypeError(f"mês inválido: {texto} (use AAAA-MM)")
    return int(ano), int(mes)


def cmd_importar_banco(a):
    """Importa do banco do Flex: NFC-e (PDV) consolidadas por mês e NF-e (ERP) do período."""
    import calendar
    import time

    from app.config import settings
    from app.ingest.flex import decodificar
    from app.ingest.flex_banco import ErroFonte, FonteFlex, consolidar_mes, proximo_mes, tabela_nfce

    cnpj = servicos.so_digitos(a.cnpj)
    meses, m = [], a.inicio
    while m <= a.fim:
        meses.append(m)
        m = proximo_mes(*m)
    try:
        with FonteFlex(settings.flex_pdv_url, settings.flex_erp_url) as fonte:
            unidade = a.unidade or fonte.unidade_da_empresa(cnpj)
            if not unidade:
                sys.exit(f"Unidade do CNPJ {cnpj} não encontrada na xmlnfe; informe --unidade.")
            print(f"CNPJ {cnpj} = unidade {unidade} no Flex | meses: {len(meses)}")
            for ano, mes in meses:
                t0 = time.perf_counter()
                if not a.sem_nfe:
                    fim_mes = date(ano, mes, calendar.monthrange(ano, mes)[1])
                    with db.sessao() as s:
                        e = _empresa(s, cnpj)
                        r = servicos.importar_arquivos(s, e, ((f"xmlnfe-{i}.xml", x) for i, x in enumerate(
                            filter(None, map(decodificar, fonte.nfe(unidade, date(ano, mes, 1), fim_mes))))))
                    print(f"{ano}-{mes:02d} NF-e: novas {r.novos} | já existentes {r.ja_existentes} | "
                          f"sem participação {r.sem_participacao} | rejeitadas {len(r.rejeitados)}")
                if not a.sem_nfce:
                    res = consolidar_mes(fonte, cnpj, unidade, ano, mes, a.paralelo)
                    if res.mes:
                        with db.sessao() as s:
                            servicos.gravar_consolidado_nfce(s, _empresa(s, cnpj), res.competencia, res.mes,
                                                             f"wrpdv:{tabela_nfce(ano, mes)}/{unidade}",
                                                             res.cancelados, res.ilegiveis)
                    print(f"{res.competencia} NFC-e: {res.cupons} cupons consolidados em "
                          f"{len(res.mes.itens) if res.mes else 0} itens | cancelados {res.cancelados} | ilegíveis "
                          f"{res.ilegiveis} | de outro CNPJ {res.outro_emitente} | repetidos {res.duplicados} | "
                          f"valor {res.mes.valor if res.mes else 0:,.2f}")
                print(f"   ({time.perf_counter() - t0:.0f}s)")
    except ErroFonte as erro:
        sys.exit(str(erro))


def cmd_flex_testar(a):
    """Confere a conexão com os bancos do Flex configurados no .env e o que há para importar."""
    from datetime import date as _date

    from app.config import settings
    from app.ingest.flex_banco import ErroFonte, FonteFlex

    hoje = _date.today()
    with FonteFlex(settings.flex_pdv_url, settings.flex_erp_url) as fonte:
        for qual, url in (("pdv", settings.flex_pdv_url), ("erp", settings.flex_erp_url)):
            if not url:
                print(f"{qual.upper()}: não configurado (RTP_FLEX_{qual.upper()}_URL no .env)")
                continue
            try:
                with fonte._conexao(qual).cursor() as cur:
                    cur.execute("SELECT current_database(), current_user, split_part(version(), ',', 1)")
                    banco, usuario, versao = cur.fetchone()
                print(f"{qual.upper()}: conectado ao banco {banco} como {usuario} ({versao})")
            except ErroFonte as erro:
                print(f"{qual.upper()}: {erro}")
                continue
            if qual == "pdv":
                print(f"   tabela de NFC-e do mês atual existe: {fonte.existe_tabela_nfce(hoje.year, hoje.month)}")
            else:
                with db.sessao() as s:
                    for e in s.scalars(select(models.Empresa)):
                        print(f"   {e.nome} ({e.cnpj}): unidade {fonte.unidade_da_empresa(e.cnpj) or '-'} no Flex")


def cmd_importar_json(a):
    """Importa NF-e e NFC-e de resultados de consulta em JSON ao banco do Flex; aplica os cancelamentos."""
    import time

    from app.ingest.flex import Contagem, chave_cancelada, iterar_resultado_json

    cnpj = servicos.so_digitos(a.cnpj)
    if getattr(a, "nfce_mes", None):
        return _importar_json_nfce_mes(cnpj, a)
    contagem, cancelados, t0 = Contagem(), set(), time.perf_counter()
    total = servicos.ResultadoImportacao()
    with db.sessao() as s:
        e = _empresa(s, cnpj)
        for arquivo in a.arquivos:
            documentos = []
            for i, xml in enumerate(iterar_resultado_json(arquivo, contagem)):
                chave = chave_cancelada(xml)
                if chave:
                    cancelados.add(chave)
                else:
                    documentos.append((f"{arquivo.stem}-{i}.xml", xml))
            r = servicos.importar_arquivos(s, e, documentos)
            for campo in ("novos", "atualizados", "ja_existentes", "sem_participacao"):
                setattr(total, campo, getattr(total, campo) + getattr(r, campo))
            total.rejeitados += r.rejeitados
            s.flush()
            print(f"{arquivo.name}: {len(documentos)} XMLs | novos {r.novos} | já existentes {r.ja_existentes}")
        marcadas = servicos.cancelar_documentos(s, e, cancelados, "flex")
    print(f"XMLs: {contagem.compactados} compactados, {contagem.texto} em texto, {contagem.falhas} ilegíveis | "
          f"cancelamentos: {len(cancelados)} ({marcadas} nota(s) já importada(s) marcada(s) como cancelada)")
    print(f"Novos: {total.novos} | completaram resumo: {total.atualizados} | já existentes: {total.ja_existentes} | "
          f"sem participação da empresa: {total.sem_participacao} | rejeitados: {len(total.rejeitados)} | "
          f"tempo: {time.perf_counter() - t0:.1f}s")
    for motivo in total.rejeitados[:5]:
        print("  rejeitado:", motivo)


def _importar_json_nfce_mes(cnpj: str, a):
    """Consolida as NFC-e de um mês a partir dos arquivos JSON dos dias e grava (substitui) o consolidado do mês."""
    import time

    from app.ingest.flex_banco import FonteArquivos, consolidar_mes

    ano, mes = a.nfce_mes
    t0 = time.perf_counter()
    res = consolidar_mes(FonteArquivos(a.arquivos, ano, mes), cnpj, "", ano, mes, a.paralelo)
    if not res.mes:
        sys.exit(f"{res.competencia}: nenhum cupom válido do CNPJ {cnpj} nos arquivos.")
    with db.sessao() as s:
        servicos.gravar_consolidado_nfce(s, _empresa(s, cnpj), res.competencia, res.mes,
                                         f"json:{len(a.arquivos)} arquivos", res.cancelados, res.ilegiveis)
    print(f"{res.competencia} NFC-e: {res.cupons} cupons consolidados em {len(res.mes.itens)} itens | cancelados "
          f"{res.cancelados} | ilegíveis {res.ilegiveis} | de outro CNPJ {res.outro_emitente} | repetidos "
          f"{res.duplicados} | valor {res.mes.valor:,.2f} | {time.perf_counter() - t0:.0f}s")


def cmd_importar_flex(a):
    """Importa as NF-e da tabela de XMLs do ERP Flex exportada em CSV, filtrando por CNPJ e período de emissão."""
    import time

    from app.ingest.flex import Contagem, iterar_documentos, resumo_rapido

    cnpj = servicos.so_digitos(a.cnpj)
    inicio, fim = (a.inicio.isoformat() if a.inicio else ""), (a.fim.isoformat() if a.fim else "9999")
    contagem, lidos, selecionados = Contagem(), 0, 0
    t0 = time.perf_counter()

    def selecionar():
        nonlocal lidos, selecionados
        for xml in iterar_documentos(a.csv, contagem):
            lidos += 1
            r = resumo_rapido(xml)
            if cnpj in (r["emitente"], r["destinatario"]) and inicio <= r["data"] <= fim:
                selecionados += 1
                yield f"{r['chave'] or lidos}.xml", xml

    with db.sessao() as s:
        e = _empresa(s, cnpj)
        r = servicos.importar_arquivos(s, e, selecionar())
    print(f"Arquivo: {lidos} documentos ({contagem.texto} em texto, {contagem.compactados} compactados, "
          f"{contagem.falhas} ilegíveis) | do CNPJ e período: {selecionados}")
    print(f"Novos: {r.novos} | completaram resumo: {r.atualizados} | já existentes: {r.ja_existentes} | "
          f"sem participação da empresa: {r.sem_participacao} | rejeitados: {len(r.rejeitados)} | "
          f"tempo: {time.perf_counter() - t0:.1f}s")
    for m in r.rejeitados[:10]:
        print("  -", m)


def cmd_certificado(a):
    senha = os.getenv(a.senha_env) if a.senha_env else getpass.getpass("Senha do certificado: ")
    with db.sessao() as s:
        e = _empresa(s, a.cnpj)
        try:
            cert = servicos.salvar_certificado(s, e, a.pfx.read_bytes(), senha or "")
        except ValueError as erro:
            sys.exit(str(erro))
    print(f"Certificado de {cert.titular} gravado (válido até {cert.validade:%d/%m/%Y}).")


def cmd_dfe(a):
    from app.dfe.sincronizar import sincronizar, sincronizar_pendentes

    if a.cnpj:
        with db.sessao() as s:
            resultados = [(a.cnpj, sincronizar(s, _empresa(s, a.cnpj)))]
    else:
        resultados = sincronizar_pendentes(db.sessao)
    for cnpj, r in resultados:
        if r.executada:
            print(f"{cnpj}: {r.completos} NF-e completas, {r.resumos} resumos, {r.cancelados} canceladas, "
                  f"{r.manifestados} ciências, {r.xml_obtidos} XML obtidos após ciência")
        for m in r.mensagens:
            print(f"{cnpj}: {m}")


def cmd_relatorio(a):
    with db.sessao() as s:
        e = _empresa(s, a.cnpj)
        analise = servicos.montar_analise(s, e, CalculadoraRTC(a.calculadora_url), a.inicio, a.fim, _anos(a.anos))
    _imprimir_resumo(analise, a.saida)


def cmd_importar_sped(a):
    with db.sessao() as s:
        relatorio = servicos.importar_sped(s, a.caminhos, a.desde)
    print(f"{len(relatorio)} arquivo(s) processado(s).")


def cmd_exportar_xml(a):
    from app.exportacao import exportar_tenant

    raiz = servicos.raiz_cnpj(a.raiz or a.cnpj or "")
    if len(raiz) != 8:
        sys.exit("Informe --raiz (8 dígitos) ou --cnpj de um dos estabelecimentos.")
    with db.sessao() as s:
        try:
            pasta = exportar_tenant(s, raiz, a.destino, a.inicio, a.fim)
        except ValueError as erro:
            sys.exit(str(erro))
    print(f"Pasta do tenant: {pasta.resolve()}")


def cmd_apuracao(a):
    import json

    from app.apuracao import conciliacao
    from app.apuracao import servico as apuracao
    from app.apuracao.cliente import ErroApuracao

    with db.sessao() as s:
        if a.acao == "verificar" and not a.cnpj:
            empresas = list(s.scalars(select(models.Empresa).join(models.SolicitacaoApuracao).where(
                models.SolicitacaoApuracao.estado.in_(apuracao.ABERTAS)).distinct()))
        else:
            if not a.cnpj:
                sys.exit("Informe --cnpj")
            empresas = [_empresa(s, a.cnpj)]
        try:
            for e in empresas:
                if a.acao == "credencial":
                    segredo = os.getenv(a.secret_env) if a.secret_env else getpass.getpass("Client Secret: ")
                    apuracao.salvar_credencial(s, e, a.client_id or "", segredo or "", a.ambiente)
                    print("Credencial gravada (cifrada).")
                elif a.acao == "solicitar":
                    sol = apuracao.solicitar(s, e, a.tipo)
                    print(f"{e.cnpj} {a.tipo}: {sol.estado} {sol.mensagem}")
                elif a.acao == "verificar":
                    for m in apuracao.verificar_pendentes(s, e):
                        print(f"{e.cnpj} {m}")
                elif a.acao == "importar":
                    n = apuracao.processar_arquivo(s, e, json.loads(a.arquivo.read_text(encoding="utf-8-sig")))
                    print(f"{n} registro(s) importado(s).")
                elif a.acao == "conciliar":
                    conc = conciliacao.conciliar(s, e, a.pa_inicio, a.pa_fim)
                    for r in conc.resumo():
                        print(f"{r['tipo']:>9}: {r['notas']} notas | XML {r['cbs_xml']:,.2f} | Receita {r['cbs_receita']:,.2f} | "
                              f"divergentes {r['divergente']} | só Receita {r['so_receita']} | só XML {r['so_xml']} | "
                              f"canceladas {r['cancelada']} | ok {r['ok']}")
                    if a.saida:
                        _exportar_conciliacao(conc, a.saida)
                        print(f"Planilha: {a.saida.resolve()}")
        except (ErroApuracao, ValueError) as erro:
            sys.exit(str(erro))


def _exportar_conciliacao(conc, destino: Path):
    from openpyxl import Workbook

    from app.relatorios.excel import _aba

    wb = Workbook()
    wb.remove(wb.active)
    _aba(wb, "Resumo", conc.resumo())
    _aba(wb, "Notas", [{"situacao": l.situacao, "lado": l.tipo, "pa": l.pa, "chave": l.chave,
                        "participante": l.participante, "cbs_xml": l.cbs_xml, "cbs_receita": l.cbs_receita,
                        "diferenca": l.diferenca, "ajustes": l.ajustes} for l in conc.linhas])
    destino.parent.mkdir(parents=True, exist_ok=True)
    wb.save(destino)


def cmd_usuarios(a):
    from app import auth

    with db.sessao() as s:
        if a.acao == "listar":
            for u in s.scalars(select(models.Usuario).order_by(models.Usuario.nome)):
                empresas = "todas" if u.papel == "admin" else ", ".join(sorted(x.raiz for x in u.acessos)) or "nenhuma"
                print(f"{u.email:35s} {u.nome:30s} {auth.PAPEIS[u.papel]:13s} {'ativo' if u.ativo else 'desativado':10s} "
                      f"{empresas}")
            return
        if not a.email:
            raise SystemExit("Informe --email.")
        senha = os.getenv(a.senha_env) if a.senha_env else getpass.getpass("Senha (mínimo 8): ")
        if not a.senha_env and senha != getpass.getpass("Confirme a senha: "):
            raise SystemExit("A confirmação não confere.")
        try:
            if a.acao == "criar":
                u = auth.criar_usuario(s, a.nome or a.email, a.email, senha, a.papel,
                                       a.empresas.split(",") if a.empresas else [])
                print(f"Usuário {u.email} criado ({auth.PAPEIS[u.papel]}).")
            else:
                u = s.scalar(select(models.Usuario).where(models.Usuario.email == a.email.strip().lower()))
                if u is None:
                    raise SystemExit(f"Usuário {a.email} não encontrado.")
                auth.trocar_senha(s, u, senha)
                print(f"Senha de {u.email} redefinida; sessões abertas encerradas.")
        except ValueError as erro:
            raise SystemExit(str(erro)) from erro


def cmd_calculadora(a):
    from app.calculadora import offline

    try:
        if a.acao == "status":
            info = offline.status()
            print(f"Instalada: {info.get('instalada') or 'não'} | rodando: {'sim' if info['rodando'] else 'não'} "
                  f"({info['url_local']})")
            if info.get("versao"):
                v = info["versao"]
                print(f"Versão local: app {v.get('versaoApp')} · base {v.get('versaoDb')} ({v.get('dataVersaoDb')})")
            st = info.get("versao_status") or {}
            if st:
                ok = st.get("aplicacaoAtualizada") and st.get("dbAtualizada")
                print(f"Segundo a própria calculadora: {'atualizada' if ok else 'DESATUALIZADA'} "
                      f"(remota: app {st.get('versaoAplicacaoRemota')} · base {st.get('versaoDbRemota')})")
            if "pacote_remoto" in info:
                r = info["pacote_remoto"]
                print(f"Pacote oficial: {r['ultima_modificacao']} ({r['tamanho'] / 1e6:.0f} MB) — "
                      f"{'ATUALIZAÇÃO DISPONÍVEL' if info['atualizacao_disponivel'] else 'igual ao instalado'}")
            for chave in ("erro_versao", "erro_remoto"):
                if info.get(chave):
                    print("!", info[chave])
        elif a.acao == "atualizar":
            offline.atualizar(forcar=a.forcar)
        elif a.acao == "iniciar":
            print(f"Calculadora local em {offline.url_local()} (PID {offline.iniciar_atual()}).")
        elif a.acao == "parar":
            offline.parar_atual()
            print("Calculadora local parada.")
        elif a.acao == "executar":
            print(f"Calculadora local em {offline.url_local()} — Ctrl+C encerra.")
            offline.executar_primeiro_plano()
        elif a.acao == "fonte":
            zips = sorted((offline.PASTA / "pacotes").glob("calculadora-*.zip"))
            if not zips:
                sys.exit("Nenhum pacote baixado. Rode: python -m app.cli calculadora atualizar")
            estado = offline.estado()
            versao = {"versaoApp": estado.get("versao_app"), "versaoDb": estado.get("versao_base"),
                      "dataVersaoDb": estado.get("data_base")}
            pacote = offline.Pacote("", estado.get("etag", ""), estado.get("ultima_modificacao", ""), 0)
            print(f"Código-fonte extraído em {offline.extrair_fonte(zips[-1], versao=versao, pacote=pacote).resolve()}")
    except offline.ErroOffline as erro:
        sys.exit(str(erro))


def cmd_analisar(a):
    premissas = Premissas(industria=a.industria, anos=_anos(a.anos))
    for campo, valor in [("cbs_referencia", a.cbs), ("ibs_uf_referencia", a.ibs_uf),
                         ("ibs_mun_referencia", a.ibs_mun), ("credito_fornecedor_simples_pct", a.credito_simples),
                         ("aliquota_das_pct", a.das)]:
        if valor is not None:
            setattr(premissas, campo, valor)
    leitura = ler_caminho(a.xml)
    print(f"XMLs lidos: {len(leitura.documentos)} | duplicados: {leitura.duplicados} | rejeitados: {len(leitura.rejeitados)}")
    for r in leitura.rejeitados[:10]:
        print("  -", r)
    overrides = ler_classificacoes(a.classificacao.read_text(encoding="utf-8-sig")) if a.classificacao else {}
    empresa = Empresa(servicos.so_digitos(a.cnpj), a.nome or a.cnpj, a.regime, a.uf.upper(), a.municipio)
    _imprimir_resumo(analisar(empresa, leitura.documentos, premissas, CalculadoraRTC(a.calculadora_url), overrides),
                     a.saida)


def main(argv: list[str] | None = None):
    p = argparse.ArgumentParser(description="RTP — impacto da reforma tributária a partir de NF-e")
    sub = p.add_subparsers(dest="comando", required=True)

    pe = sub.add_parser("empresa", help="cadastrar ou listar empresas")
    pe.add_argument("acao", choices=["criar", "listar", "excluir"])
    pe.add_argument("--confirmar", help="excluir: repita o CNPJ para confirmar")
    pe.add_argument("--cnpj")
    pe.add_argument("--nome", default="")
    pe.add_argument("--regime", choices=["real", "presumido", "simples"])
    pe.add_argument("--uf")
    pe.add_argument("--municipio", type=int, help="código IBGE")
    pe.add_argument("--industria", action="store_true")
    pe.set_defaults(func=cmd_empresa)

    pi = sub.add_parser("importar", help="importar pasta/ZIP de XMLs para uma empresa")
    pi.add_argument("--cnpj", required=True)
    pi.add_argument("--xml", required=True, type=Path)
    pi.set_defaults(func=cmd_importar)

    pf = sub.add_parser("importar-flex", help="importar NF-e do CSV da tabela de XMLs do ERP Flex")
    pf.add_argument("--cnpj", required=True)
    pf.add_argument("--csv", required=True, type=Path)
    pf.add_argument("--inicio", type=date.fromisoformat, help="data de emissão inicial (AAAA-MM-DD)")
    pf.add_argument("--fim", type=date.fromisoformat, help="data de emissão final (AAAA-MM-DD)")
    pf.set_defaults(func=cmd_importar_flex)

    pb = sub.add_parser("importar-banco", help="importar NFC-e (consolidadas) e NF-e direto do banco do Flex")
    pb.add_argument("--cnpj", required=True)
    pb.add_argument("--inicio", required=True, type=_mes, help="mês inicial (AAAA-MM)")
    pb.add_argument("--fim", required=True, type=_mes, help="mês final (AAAA-MM)")
    pb.add_argument("--unidade", help="código da loja no Flex (ex.: 001); sem ele, descobre pela xmlnfe")
    pb.add_argument("--sem-nfe", action="store_true", help="só as NFC-e")
    pb.add_argument("--sem-nfce", action="store_true", help="só as NF-e")
    pb.add_argument("--paralelo", type=int, help="processos para ler os cupons (padrão: núcleos - 1)")
    pb.set_defaults(func=cmd_importar_banco)

    pt = sub.add_parser("flex-testar", help="conferir a conexão com o banco do Flex (.env)")
    pt.set_defaults(func=cmd_flex_testar)

    pj = sub.add_parser("importar-json", help="importar NF-e/NFC-e de resultados de consulta (JSON) ao banco do Flex")
    pj.add_argument("--cnpj", required=True)
    pj.add_argument("arquivos", nargs="+", type=Path)
    pj.add_argument("--nfce-mes", type=_mes, help="consolidar as NFC-e do mês AAAA-MM (arquivos de xmlpdv_MMAA) em vez "
                                                  "de gravar cupom a cupom")
    pj.add_argument("--paralelo", type=int, help="processos para ler os cupons (padrão: núcleos - 1)")
    pj.set_defaults(func=cmd_importar_json)

    pc = sub.add_parser("certificado", help="gravar o certificado A1 (cifrado) de uma empresa")
    pc.add_argument("--cnpj", required=True)
    pc.add_argument("--pfx", required=True, type=Path)
    pc.add_argument("--senha-env", help="nome da variável de ambiente com a senha (senão, é perguntada)")
    pc.set_defaults(func=cmd_certificado)

    pd = sub.add_parser("dfe", help="baixar NF-e da SEFAZ (todas as empresas com consulta liberada, ou uma)")
    pd.add_argument("--cnpj")
    pd.set_defaults(func=cmd_dfe)

    pr = sub.add_parser("relatorio", help="Excel a partir das notas gravadas de uma empresa")
    pr.add_argument("--cnpj", required=True)
    pr.add_argument("--inicio", type=date.fromisoformat)
    pr.add_argument("--fim", type=date.fromisoformat)
    pr.add_argument("--anos")
    pr.add_argument("--saida", type=Path, default=Path("relatorios/analise.xlsx"))
    pr.add_argument("--calculadora-url")
    pr.set_defaults(func=cmd_relatorio)

    ps = sub.add_parser("importar-sped", help="importar EFD ICMS/IPI e EFD-Contribuições (pastas ou arquivos)")
    ps.add_argument("caminhos", nargs="+", type=Path)
    ps.add_argument("--desde", help="competência inicial AAAA-MM (as pastas costumam guardar anos de arquivos)")
    ps.set_defaults(func=cmd_importar_sped)

    px = sub.add_parser("exportar-xml", help="gravar os XMLs do banco numa pasta por tenant (raiz do CNPJ)")
    px.add_argument("--raiz", help="8 primeiros dígitos do CNPJ (todos os estabelecimentos)")
    px.add_argument("--cnpj", help="CNPJ de um dos estabelecimentos (usa a raiz dele)")
    px.add_argument("--destino", type=Path, default=Path("dados/tenants"))
    px.add_argument("--inicio", type=date.fromisoformat)
    px.add_argument("--fim", type=date.fromisoformat)
    px.set_defaults(func=cmd_exportar_xml)

    pp = sub.add_parser("apuracao", help="API de apuração da CBS da Receita e conciliação")
    pp.add_argument("acao", choices=["credencial", "solicitar", "verificar", "importar", "conciliar"])
    pp.add_argument("--cnpj")
    pp.add_argument("--client-id")
    pp.add_argument("--secret-env", help="variável de ambiente com o Client Secret (senão, é perguntado)")
    pp.add_argument("--ambiente", choices=["prr", "pro"], default="prr")
    pp.add_argument("--tipo", choices=["debitos", "creditos"])
    pp.add_argument("--arquivo", type=Path)
    pp.add_argument("--pa-inicio", help="AAAA-MM")
    pp.add_argument("--pa-fim", help="AAAA-MM")
    pp.add_argument("--saida", type=Path)
    pp.set_defaults(func=cmd_apuracao)

    pr2 = sub.add_parser("importar-vendas-erp", help="NFC-e pela venda do PDV no ERP (loja sem XML dos cupons)")
    pr2.add_argument("--cnpj")
    pr2.add_argument("--cupons", type=Path, help="resultado JSON com mes, autorizados, cancelados (wrpdv.movnfce)")
    pr2.add_argument("--consulta", nargs=3, metavar=("UNIDADE", "INICIO", "FIM"), help="só mostra o SQL a rodar")
    pr2.add_argument("arquivos", nargs="*", type=Path)
    pr2.set_defaults(func=cmd_importar_vendas_erp)

    pn = sub.add_parser("importar-nfce-pasta", help="NFC-e de um mês a partir de uma pasta de XMLs (backup do PDV)")
    pn.add_argument("--cnpj", required=True)
    pn.add_argument("--mes", required=True, type=_mes, help="AAAA-MM")
    pn.add_argument("--de", type=date.fromisoformat, help="primeiro dia de emissão aproveitado dos XMLs")
    pn.add_argument("--ate", type=date.fromisoformat, help="último dia de emissão aproveitado dos XMLs")
    pn.add_argument("--erp", nargs="+", type=Path, default=(),
                    help="resultados da consulta de importar-vendas-erp só com os dias fora de --de/--ate")
    pn.add_argument("--cupons", type=Path, help="resultado JSON com mes, autorizados, cancelados, total (movnfce)")
    pn.add_argument("--paralelo", type=int, help="processos para ler os cupons (padrão: núcleos - 1)")
    pn.add_argument("pasta", type=Path)
    pn.set_defaults(func=cmd_importar_nfce_pasta)

    pc2 = sub.add_parser("importar-cadastro-flex", help="cadastro de produtos e tributação do Flex (revisão de cadastro)")
    pc2.add_argument("--raiz", required=True, help="raiz do CNPJ da empresa (8 dígitos)")
    pc2.add_argument("--uf", help="UF das vendas (padrão: a da matriz)")
    pc2.add_argument("--consulta", action="store_true", help="só mostra as três consultas a rodar no banco do ERP")
    pc2.add_argument("arquivos", nargs="*", type=Path,
                     help="resultados das consultas em JSON; sem arquivos, lê direto do banco (RTP_FLEX_ERP_URL)")
    pc2.set_defaults(func=cmd_importar_cadastro_flex)

    pp2 = sub.add_parser("importar-perdas-flex", help="perdas de estoque do Flex por produto (anulação de crédito)")
    pp2.add_argument("--raiz", required=True, help="raiz do CNPJ da empresa (8 dígitos)")
    pp2.add_argument("--inicio", required=True, type=date.fromisoformat, help="AAAA-MM-DD")
    pp2.add_argument("--fim", required=True, type=date.fromisoformat, help="AAAA-MM-DD")
    pp2.add_argument("--consulta", action="store_true", help="só mostra a consulta a rodar no banco do ERP")
    pp2.add_argument("arquivos", nargs="*", type=Path,
                     help="resultados da consulta em JSON; sem arquivos, lê direto do banco (RTP_FLEX_ERP_URL)")
    pp2.set_defaults(func=cmd_importar_perdas_flex)

    pv = sub.add_parser("revisao-classificacao", help="planilha de produtos por venda para a revisão fiscal")
    pv.add_argument("--raiz", required=True, help="8 primeiros dígitos do CNPJ")
    pv.add_argument("--saida", type=Path, required=True)
    pv.set_defaults(func=cmd_revisao_classificacao)

    pm = sub.add_parser("migrar-banco", help="copiar o banco atual para outro vazio (ex.: Supabase), conferindo")
    pm.set_defaults(func=cmd_migrar_banco)

    pb = sub.add_parser("backup", help="cópia de segurança do banco (SQLite ou PostgreSQL) num arquivo SQLite")
    pb.add_argument("--destino", type=Path, default=Path("dados/backup"))
    pb.add_argument("--manter", type=int, default=7, help="quantas cópias guardar (as mais antigas são apagadas)")
    pb.set_defaults(func=cmd_backup)

    pu = sub.add_parser("usuarios", help="usuários da interface web: listar, criar, redefinir senha")
    pu.add_argument("acao", choices=["listar", "criar", "senha"])
    pu.add_argument("--email")
    pu.add_argument("--nome", default="")
    pu.add_argument("--papel", choices=["admin", "gestor", "consulta"], default="consulta")
    pu.add_argument("--empresas", default="", help="raízes de CNPJ (8 dígitos) separadas por vírgula")
    pu.add_argument("--senha-env", help="variável de ambiente com a senha (sem perguntar no terminal)")
    pu.set_defaults(func=cmd_usuarios)

    pk = sub.add_parser("calculadora", help="calculadora RTC local: status, atualizar, iniciar, parar")
    pk.add_argument("acao", choices=["status", "atualizar", "iniciar", "parar", "fonte", "executar"])
    pk.add_argument("--forcar", action="store_true", help="atualizar mesmo sem versão nova ou com divergência")
    pk.set_defaults(func=cmd_calculadora)

    pa = sub.add_parser("analisar", help="análise avulsa de uma pasta/ZIP, sem gravar no banco")
    pa.add_argument("--cnpj", required=True)
    pa.add_argument("--nome", default="")
    pa.add_argument("--regime", required=True, choices=["real", "presumido", "simples"])
    pa.add_argument("--uf", required=True)
    pa.add_argument("--municipio", required=True, type=int, help="código IBGE")
    pa.add_argument("--xml", required=True, type=Path)
    pa.add_argument("--classificacao", type=Path, help="CSV codigo_ou_ncm;cst;cclasstrib")
    pa.add_argument("--saida", type=Path, default=Path("relatorios/analise.xlsx"))
    pa.add_argument("--anos")
    pa.add_argument("--industria", action="store_true")
    pa.add_argument("--cbs", type=Decimal)
    pa.add_argument("--ibs-uf", type=Decimal)
    pa.add_argument("--ibs-mun", type=Decimal)
    pa.add_argument("--credito-simples", type=Decimal)
    pa.add_argument("--das", type=Decimal)
    pa.add_argument("--calculadora-url")
    pa.set_defaults(func=cmd_analisar)

    a = p.parse_args(argv)
    if a.comando == "apuracao" and ((a.acao == "solicitar" and not a.tipo) or (a.acao == "importar" and not a.arquivo)
                                    or (a.acao == "credencial" and not a.client_id)):
        p.error("apuracao: solicitar exige --tipo; importar exige --arquivo; credencial exige --client-id")
    if a.comando == "empresa" and a.acao == "criar" and not all([a.cnpj, a.regime, a.uf, a.municipio]):
        p.error("empresa criar exige --cnpj, --regime, --uf e --municipio")
    db.criar_tabelas()
    from app.calculadora.client import CalculadoraIndisponivel
    try:
        a.func(a)
    except CalculadoraIndisponivel as erro:
        sys.exit(f"{erro}\nAnálise interrompida: sem a calculadora oficial não há cálculo. "
                 f"Inicie-a com: python -m app.cli calculadora executar")


if __name__ == "__main__":
    main()
