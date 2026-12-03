"""Interface web: empresas, certificado A1, sincronização DF-e, importação de XML, revisão de classificação e
painel de impacto.

Executar: python -m uvicorn app.api.main:app --port 8000   (escuta só em 127.0.0.1 por padrão)
Toda tela exige login (usuários em app/auth.py). O primeiro administrador é criado na tela /primeiro-acesso, só a
partir desta máquina, ou por `python -m app.cli usuarios criar`.
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import threading
import time
from collections import Counter, OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import delete, func, select

from app import auth, cobertura
from app import classificacao as classif
from app import db, models, servicos
from app.engine.cenarios import anexos_por_ncm, consenso_fornecedores, declaracoes_fornecedores, xml_incompativeis
from app.engine.premissas import TRANSICAO
from app.api.grafico import linha_do_tempo
from app.apuracao import conciliacao
from app.apuracao import servico as apuracao
from app.apuracao.cliente import ErroApuracao
from app.calculadora.client import CalculadoraIndisponivel, CalculadoraRTC, ErroCalculadora
from app.config import settings
from app.dfe.certificado import CertificadoInvalido
from app.dfe.sincronizar import sincronizar, sincronizar_pendentes
from app.ingest.arquivos import ler_classificacoes
from app.relatorios import agregacao, negociacao
from app.relatorios import cadastro as relatorio_cadastro
from app.relatorios.excel import exportar, exportar_negociacao, exportar_pauta

log = logging.getLogger(__name__)
calculadora = CalculadoraRTC()
AVISOS: dict[int | str, list[str]] = {}  # mensagens exibidas uma vez (empresa, "grupo:raiz", "usuarios"...)


def _verificar_apuracoes():
    with db.sessao() as s:
        ids = set(s.scalars(select(models.SolicitacaoApuracao.empresa_id)
                            .where(models.SolicitacaoApuracao.estado.in_(apuracao.ABERTAS))))
    for id_ in ids:
        with db.sessao() as s:
            apuracao.verificar_pendentes(s, s.get(models.Empresa, id_))


async def _agendador():
    while True:
        for nome, tarefa in (("DF-e", lambda: sincronizar_pendentes(db.sessao)), ("apuração", _verificar_apuracoes)):
            try:
                await asyncio.to_thread(tarefa)
            except Exception:  # noqa: BLE001 — o agendador não pode morrer
                log.exception("Falha na tarefa agendada de %s", nome)
        await asyncio.sleep(settings.dfe_intervalo_minutos * 60)


def _garantir_calculadora_local():
    """Se o sistema aponta para a calculadora local instalada e ela está parada, inicia."""
    from app.calculadora import offline

    if (not settings.calculadora_iniciar or settings.calculadora_url.rstrip("/") != offline.url_local()
            or not offline.estado().get("versao_dir")):
        return
    try:
        offline.iniciar_atual()
    except offline.ErroOffline:
        log.exception("Não foi possível iniciar a calculadora local")


def _aquecer_analises():
    """Deixa pronta, no período padrão, a análise de cada pessoa jurídica com mais de um estabelecimento — a visão que
    o comercial usa para negociar — e as compras do primeiro ano da transição."""
    with db.sessao() as s:
        raizes = Counter(servicos.raiz_cnpj(e.cnpj) for e in s.scalars(select(models.Empresa)))
    for raiz, estabelecimentos in raizes.items():
        if estabelecimentos < 2:
            continue
        try:
            _, a = _analise_grupo(raiz, None, None)
            _compras_do_ano(a, a.premissas.anos[0])
            log.info("Análise do grupo %s pronta (%d itens)", raiz, len(a.itens))
        except Exception:  # noqa: BLE001 — sem a análise pronta, a tela calcula na primeira visita
            log.exception("Não foi possível preparar a análise do grupo %s", raiz)


@asynccontextmanager
async def ciclo_de_vida(_app: FastAPI):
    db.criar_tabelas()
    await asyncio.to_thread(_garantir_calculadora_local)
    tarefa = asyncio.create_task(_agendador()) if settings.dfe_agendador else None
    if settings.aquecer_analises:
        asyncio.get_running_loop().run_in_executor(None, _aquecer_analises)
    yield
    if tarefa:
        tarefa.cancel()


# --- Acesso: sessão, perfil e empresas liberadas para o usuário ----------------------------------------------------

ROTAS_PUBLICAS = {"/login", "/primeiro-acesso", "/saude"}
ROTAS_DE_QUALQUER_PERFIL = {"/sair", "/conta"}      # alterações que o perfil de consulta também faz
ENDERECOS_LOCAIS = {"127.0.0.1", "::1"}
MAX_TENTATIVAS, JANELA_TENTATIVAS = 5, 600         # logins errados por IP em 10 minutos
_TENTATIVAS: dict[str, list[float]] = {}


def autenticar(request: Request):
    """Toda rota passa aqui: exige sessão, confere se a empresa da URL (empresa_id ou raiz) está liberada para o
    usuário e bloqueia alterações do perfil de consulta. Empresa não liberada responde 404, como se não existisse."""
    caminho = request.url.path
    if caminho in ROTAS_PUBLICAS or caminho.startswith("/webhooks/"):
        return
    token = request.cookies.get(auth.COOKIE)
    with db.sessao() as s:
        u = auth.usuario_da_sessao(s, token) if token else None
        if u is None:
            if request.method == "GET":
                destino = caminho + (f"?{request.url.query}" if request.url.query else "")
                raise HTTPException(303, "Login necessário",
                                    headers={"Location": "/login?" + urlencode({"prox": destino})})
            raise HTTPException(401, "Login necessário")
        raiz = request.path_params.get("raiz")
        if "empresa_id" in request.path_params:
            id_ = str(request.path_params["empresa_id"])
            e = s.get(models.Empresa, int(id_)) if id_.isdigit() else None
            if e is None:
                raise HTTPException(404, "Empresa não encontrada")
            raiz = servicos.raiz_cnpj(e.cnpj)
        if raiz is not None and not u.ve(raiz):
            raise HTTPException(404, "Empresa não encontrada")
    if request.method not in ("GET", "HEAD") and not u.pode_editar and caminho not in ROTAS_DE_QUALQUER_PERFIL:
        raise HTTPException(403, "Seu perfil é de consulta: pode ver e exportar, não alterar.")
    request.state.usuario = u


def _usuario(request: Request) -> auth.Logado:
    return request.state.usuario


def _exigir(request: Request, *papeis: str) -> auth.Logado:
    u = _usuario(request)
    if u.papel not in papeis:
        raise HTTPException(403, "Seu perfil não permite esta ação.")
    return u


_docs = settings.documentacao_api
app = FastAPI(title="Bix Inteligência Tributária", lifespan=ciclo_de_vida,
              dependencies=[Depends(autenticar)], docs_url="/docs" if _docs else None,
              redoc_url="/redoc" if _docs else None, openapi_url="/openapi.json" if _docs else None)
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


def _brl(v) -> str:
    if v is None:
        return "—"
    return f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _pct(v) -> str:
    return "—" if v is None else f"{v:.2f}".replace(".", ",") + "%"


def _nome_proprio(v: str) -> str:
    """'MATO GROSSO DO SUL' -> 'Mato Grosso do Sul'."""
    return " ".join(p if p in ("de", "do", "da", "dos", "das", "e") else p.capitalize() for p in v.lower().split())


templates.env.filters["brl"] = _brl
templates.env.filters["pct"] = _pct
templates.env.filters["nome_proprio"] = _nome_proprio


def _avisar(empresa_id: int, *mensagens: str):
    AVISOS.setdefault(empresa_id, []).extend(m for m in mensagens if m)


def _ir(empresa_id: int, pagina: str = "") -> RedirectResponse:
    return RedirectResponse(f"/empresas/{empresa_id}{pagina}", status_code=303)


def _carregar(s, empresa_id: int) -> models.Empresa:
    e = s.get(models.Empresa, empresa_id)
    if not e:
        raise HTTPException(404, "Empresa não encontrada")
    return e


def _render(request: Request, nome: str, **ctx):
    """Página com o menu: a empresa (pessoa jurídica) e, dentro dela, os estabelecimentos — o atual aberto com as
    suas seções."""
    ctx.setdefault("usuario", getattr(request.state, "usuario", None))
    e = ctx.get("e")
    if "grupo" in ctx:
        ctx.setdefault("corp", ctx["grupo"])
    elif isinstance(e, models.Empresa):
        with db.sessao() as s:
            ctx["corp"] = _Grupo(servicos.estabelecimentos_da_raiz(s, servicos.raiz_cnpj(e.cnpj)))
        ctx["estab_atual"] = e.id
    return templates.TemplateResponse(request, nome, ctx)


def _locais(uf: str = "") -> dict:
    """UFs e municípios da base oficial da calculadora para os campos de endereço. Sem a calculadora, os campos viram
    texto (UF e código IBGE)."""
    if not hasattr(calculadora, "ufs"):
        return {"ufs": [], "municipios": []}
    try:
        ufs = calculadora.ufs()
        return {"ufs": ufs, "municipios": calculadora.municipios(uf) if uf else []}
    except (CalculadoraIndisponivel, ErroCalculadora):
        return {"ufs": [], "municipios": []}


def _nomes_municipios(empresas: list[models.Empresa]) -> dict[int, str]:
    nomes: dict[int, str] = {}
    if not hasattr(calculadora, "municipios"):
        return nomes
    for uf in {e.uf for e in empresas}:
        try:
            nomes.update({m["codigo"]: m["nome"] for m in calculadora.municipios(uf)})
        except (CalculadoraIndisponivel, ErroCalculadora):
            pass
    return nomes


def _cnpj_valido(cnpj: str) -> bool:
    """Dígitos verificadores do CNPJ (evita cadastrar estabelecimento com CNPJ digitado errado)."""
    if len(cnpj) != 14 or not cnpj.isdigit() or len(set(cnpj)) == 1:
        return False
    for n in (12, 13):
        pesos = list(range(n - 7, 1, -1)) + list(range(9, 1, -1))
        resto = sum(int(d) * p for d, p in zip(cnpj[:n], pesos)) % 11
        if int(cnpj[n]) != (0 if resto < 2 else 11 - resto):
            return False
    return True


# --- Login, primeiro acesso, conta e usuários ----------------------------------------------------------------------

def _destino(prox: str) -> str:
    return prox if prox.startswith("/") and not prox.startswith("//") else "/"


def _com_sessao(resposta: Response, request: Request, token: str) -> Response:
    resposta.set_cookie(auth.COOKIE, token, httponly=True, samesite="lax", secure=request.url.scheme == "https")
    return resposta


def _tela_login(request: Request, erro: str = "", prox: str = "/", status: int = 200):
    r = _render(request, "login.html", sem_menu=True, erro=erro, prox=prox)
    r.status_code = status
    return r


@app.get("/login", response_class=HTMLResponse)
def tela_login(request: Request, prox: str = "/"):
    with db.sessao() as s:
        if not auth.ha_usuarios(s):
            return RedirectResponse("/primeiro-acesso", status_code=303)
    return _tela_login(request, prox=_destino(prox))


@app.post("/login")
def entrar(request: Request, email: str = Form(...), senha: str = Form(...), prox: str = Form("/")):
    ip = request.client.host if request.client else "?"
    agora = time.time()
    erros = [t for t in _TENTATIVAS.get(ip, []) if agora - t < JANELA_TENTATIVAS]
    if len(erros) >= MAX_TENTATIVAS:
        return _tela_login(request, "Muitas tentativas erradas. Aguarde alguns minutos.", prox, 429)
    with db.sessao() as s:
        u = auth.verificar_login(s, email, senha)
        if u is None:
            _TENTATIVAS[ip] = erros + [agora]
            return _tela_login(request, "E-mail ou senha incorretos.", prox, 401)
        token = auth.abrir_sessao(s, u)
    _TENTATIVAS.pop(ip, None)
    return _com_sessao(RedirectResponse(_destino(prox), status_code=303), request, token)


def _primeiro_acesso_local(request: Request) -> bool:
    """Só quem está na máquina do servidor, direto: o que chega pelo proxy do domínio (que fica na mesma máquina e
    anota o cliente em X-Forwarded-For) também parece local e não vale."""
    return (bool(request.client) and request.client.host in ENDERECOS_LOCAIS
            and "x-forwarded-for" not in request.headers)


@app.get("/primeiro-acesso", response_class=HTMLResponse)
def tela_primeiro_acesso(request: Request):
    with db.sessao() as s:
        if auth.ha_usuarios(s):
            return RedirectResponse("/login", status_code=303)
    return _render(request, "primeiro_acesso.html", sem_menu=True, erro="", local=_primeiro_acesso_local(request),
                   dados={})


@app.post("/primeiro-acesso")
def criar_primeiro_administrador(request: Request, nome: str = Form(...), email: str = Form(...),
                                 senha: str = Form(...), confirmacao: str = Form(...)):
    """Cria o primeiro administrador. Só quando ainda não há usuário e só a partir da própria máquina do servidor."""
    if not _primeiro_acesso_local(request):
        raise HTTPException(403, "O primeiro administrador só pode ser criado na máquina do servidor.")
    with db.sessao() as s:
        if auth.ha_usuarios(s):
            return RedirectResponse("/login", status_code=303)
        try:
            if senha != confirmacao:
                raise ValueError("A confirmação não confere com a senha.")
            u = auth.criar_usuario(s, nome, email, senha, "admin")
        except ValueError as erro:
            return _render(request, "primeiro_acesso.html", sem_menu=True, erro=str(erro), local=True,
                           dados={"nome": nome, "email": email})
        token = auth.abrir_sessao(s, u)
    return _com_sessao(RedirectResponse("/", status_code=303), request, token)


@app.post("/sair")
def sair(request: Request):
    token = request.cookies.get(auth.COOKIE)
    if token:
        with db.sessao() as s:
            auth.encerrar_sessao(s, token)
    resposta = RedirectResponse("/login", status_code=303)
    resposta.delete_cookie(auth.COOKIE)
    return resposta


def _empresas_visiveis(s, u: auth.Logado) -> list[dict]:
    """Empresas (raiz do CNPJ) que o usuário vê: nome da matriz e estabelecimentos, para listas e permissões."""
    por_raiz: dict[str, list[models.Empresa]] = defaultdict(list)
    for e in s.scalars(select(models.Empresa)):
        if u.ve(servicos.raiz_cnpj(e.cnpj)):
            por_raiz[servicos.raiz_cnpj(e.cnpj)].append(e)
    saida = []
    for raiz, es in por_raiz.items():
        es.sort(key=lambda e: e.cnpj[8:12])
        saida.append({"raiz": raiz, "nome": es[0].nome, "regime": es[0].regime, "uf": es[0].uf, "empresas": es})
    return sorted(saida, key=lambda x: x["nome"].lower())


@app.get("/conta", response_class=HTMLResponse)
def tela_conta(request: Request):
    u = _usuario(request)
    with db.sessao() as s:
        empresas = _empresas_visiveis(s, u)
    return _render(request, "conta.html", aba="conta", empresas=empresas, erro="",
                   avisos=AVISOS.pop(f"conta:{u.id}", []))


@app.post("/conta")
def trocar_minha_senha(request: Request, senha_atual: str = Form(...), nova: str = Form(...),
                       confirmacao: str = Form(...)):
    u = _usuario(request)
    with db.sessao() as s:
        usuario = s.get(models.Usuario, u.id)
        try:
            if not auth.confere_senha(senha_atual, usuario.senha_hash):
                raise ValueError("A senha atual não confere.")
            if nova != confirmacao:
                raise ValueError("A confirmação não confere com a nova senha.")
            auth.trocar_senha(s, usuario, nova)       # encerra todas as sessões, inclusive esta
        except ValueError as erro:
            empresas = _empresas_visiveis(s, u)
            return _render(request, "conta.html", aba="conta", empresas=empresas, erro=str(erro))
        token = auth.abrir_sessao(s, usuario)
    AVISOS.setdefault(f"conta:{u.id}", []).append("Senha alterada. As outras sessões abertas foram encerradas.")
    return _com_sessao(RedirectResponse("/conta", status_code=303), request, token)


def _pode_gerir(editor: auth.Logado, alvo: models.Usuario) -> bool:
    """O administrador gere todos; o gestor, os usuários que só veem empresas dele (nunca um administrador)."""
    if editor.admin:
        return True
    raizes = {a.raiz for a in alvo.acessos}
    return alvo.papel != "admin" and bool(raizes) and raizes <= editor.raizes


def _validar_permissoes(editor: auth.Logado, papel: str, empresas: list[str]):
    if papel not in auth.PAPEIS:
        raise ValueError("Perfil inválido.")
    if not editor.admin:
        if papel == "admin":
            raise ValueError("Só um administrador cria outro administrador.")
        if not empresas:
            raise ValueError("Escolha ao menos uma empresa.")
        if not set(empresas) <= editor.raizes:
            raise ValueError("Você só pode liberar as empresas a que tem acesso.")


def _tela_usuarios(request: Request, erro: str = "", dados: dict | None = None):
    u = _usuario(request)
    with db.sessao() as s:
        usuarios = [x for x in s.scalars(select(models.Usuario).order_by(models.Usuario.nome)) if _pode_gerir(u, x)]
        linhas = [{"u": x, "raizes": sorted(a.raiz for a in x.acessos)} for x in usuarios]
        empresas = _empresas_visiveis(s, u)
    nomes = {x["raiz"]: x["nome"] for x in empresas}
    return _render(request, "usuarios.html", aba="usuarios", linhas=linhas, empresas=empresas, nomes=nomes,
                   papeis=auth.PAPEIS, erro=erro, dados=dados or {}, avisos=AVISOS.pop("usuarios", []))


@app.get("/usuarios", response_class=HTMLResponse)
def tela_usuarios(request: Request):
    _exigir(request, "admin", "gestor")
    return _tela_usuarios(request)


@app.post("/usuarios")
def criar_usuario(request: Request, nome: str = Form(...), email: str = Form(...), senha: str = Form(...),
                  papel: str = Form(...), empresas: list[str] = Form([])):
    editor = _exigir(request, "admin", "gestor")
    try:
        _validar_permissoes(editor, papel, empresas)
        with db.sessao() as s:
            auth.criar_usuario(s, nome, email, senha, papel, [] if papel == "admin" else empresas)
    except ValueError as erro:
        return _tela_usuarios(request, str(erro), {"nome": nome, "email": email, "papel": papel, "empresas": empresas})
    AVISOS.setdefault("usuarios", []).append(f"Usuário {email.strip().lower()} criado. Passe a senha inicial a ele; "
                                              f"ele pode trocá-la em Minha conta.")
    return RedirectResponse("/usuarios", status_code=303)


@app.get("/usuarios/{usuario_id}", response_class=HTMLResponse)
def tela_usuario(request: Request, usuario_id: int):
    editor = _exigir(request, "admin", "gestor")
    with db.sessao() as s:
        alvo = s.get(models.Usuario, usuario_id)
        if alvo is None or not _pode_gerir(editor, alvo):
            raise HTTPException(404, "Usuário não encontrado")
        raizes = {a.raiz for a in alvo.acessos}
        empresas = _empresas_visiveis(s, editor)
        return _render(request, "usuario.html", aba="usuarios", alvo=alvo, raizes=raizes, empresas=empresas,
                       papeis=auth.PAPEIS, erro="")


@app.post("/usuarios/{usuario_id}")
def salvar_usuario(request: Request, usuario_id: int, nome: str = Form(...), papel: str = Form(...),
                   ativo: bool = Form(False), empresas: list[str] = Form([]), nova_senha: str = Form("")):
    editor = _exigir(request, "admin", "gestor")
    with db.sessao() as s:
        alvo = s.get(models.Usuario, usuario_id)
        if alvo is None or not _pode_gerir(editor, alvo):
            raise HTTPException(404, "Usuário não encontrado")
        try:
            if alvo.id == editor.id:                  # ninguém tira o próprio acesso por engano
                papel, ativo = alvo.papel, True
            _validar_permissoes(editor, papel, empresas)
            if not nome.strip():
                raise ValueError("Informe o nome.")
            # o gestor só mexe nas empresas dele: as que ele não vê continuam como estavam
            fora_do_editor = set() if editor.admin else {a.raiz for a in alvo.acessos} - editor.raizes
            alvo.nome, alvo.papel = nome.strip(), papel
            auth.definir_acessos(alvo, [] if papel == "admin" else set(empresas) | fora_do_editor)
            if alvo.ativo and not ativo:
                auth.encerrar_sessoes(s, alvo.id)
            alvo.ativo = ativo
            if nova_senha:
                auth.trocar_senha(s, alvo, nova_senha)
        except ValueError as erro:
            s.rollback()
            alvo = s.get(models.Usuario, usuario_id)
            return _render(request, "usuario.html", aba="usuarios", alvo=alvo, raizes={a.raiz for a in alvo.acessos},
                           empresas=_empresas_visiveis(s, editor), papeis=auth.PAPEIS, erro=str(erro))
    AVISOS.setdefault("usuarios", []).append("Usuário atualizado." + (" Senha redefinida." if nova_senha else ""))
    return RedirectResponse("/usuarios", status_code=303)



# --- Empresas (pessoa jurídica) e estabelecimentos -----------------------------------------------------------------

def _notas_completas(s) -> dict[int, int]:
    return dict(s.execute(select(models.DocumentoFiscal.empresa_id, func.count())
                          .where(models.DocumentoFiscal.situacao == "completo")
                          .group_by(models.DocumentoFiscal.empresa_id)).all())


@app.get("/", response_class=HTMLResponse)
def inicio(request: Request):
    """As empresas que o usuário vê — uma linha por pessoa jurídica; os estabelecimentos ficam dentro dela."""
    u = _usuario(request)
    with db.sessao() as s:
        notas = _notas_completas(s)
        empresas = [{**x, "estabelecimentos": len(x["empresas"]), "notas": sum(notas.get(e.id, 0) for e in x["empresas"]),
                     "certificado": any(e.certificado for e in x["empresas"])} for x in _empresas_visiveis(s, u)]
    return _render(request, "inicio.html", empresas=empresas, calc=calculadora.identificacao() if u.admin else None,
                   calc_local=settings.calculadora_url.startswith("http://localhost"))


@app.get("/municipios")
def municipios(uf: str):
    """Municípios da UF (base oficial da calculadora), para o campo de município dos cadastros."""
    try:
        return JSONResponse(calculadora.municipios(uf))
    except (CalculadoraIndisponivel, ErroCalculadora) as erro:
        raise HTTPException(503, str(erro)) from erro


def _novo_estabelecimento(s, cnpj: str, nome: str, regime: str, uf: str, municipio: str,
                          industria: bool) -> models.Empresa:
    cnpj = servicos.so_digitos(cnpj)
    if not _cnpj_valido(cnpj):
        raise ValueError("CNPJ inválido: confira os 14 dígitos.")
    if not municipio.strip().isdigit():
        raise ValueError("Escolha o município.")
    return servicos.criar_empresa(s, cnpj, nome.strip(), regime, uf, int(municipio), industria)


@app.get("/empresas/nova", response_class=HTMLResponse)
def tela_nova_empresa(request: Request, uf: str = "MG"):
    _exigir(request, "admin", "gestor")
    return _render(request, "empresa_nova.html", aba="nova", erro="", dados={"uf": uf}, **_locais(uf))


@app.post("/empresas")
def criar_empresa(request: Request, cnpj: str = Form(...), nome: str = Form(...), regime: str = Form(...),
                  uf: str = Form(...), municipio: str = Form(""), industria: bool = Form(False)):
    """Cadastra a empresa pelo estabelecimento matriz. O gestor que cadastra passa a ver a empresa."""
    u = _exigir(request, "admin", "gestor")
    raiz = servicos.raiz_cnpj(cnpj)
    try:
        with db.sessao() as s:
            if servicos.estabelecimentos_da_raiz(s, raiz):
                raise ValueError("Esta empresa (raiz do CNPJ) já está cadastrada: inclua o estabelecimento dentro dela.")
            _novo_estabelecimento(s, cnpj, nome, regime, uf, municipio, industria)
            if not u.admin:
                s.add(models.AcessoEmpresa(usuario_id=u.id, raiz=raiz))
    except ValueError as erro:
        dados = {"cnpj": cnpj, "nome": nome, "regime": regime, "uf": uf, "municipio": municipio, "industria": industria}
        return _render(request, "empresa_nova.html", aba="nova", erro=str(erro), dados=dados, **_locais(uf))
    AVISOS.setdefault(f"grupo:{raiz}", []).append("Empresa cadastrada. Inclua as filiais abaixo e importe as notas em "
                                                  "cada estabelecimento.")
    return RedirectResponse(f"/grupos/{raiz}", status_code=303)


@app.get("/grupos/{raiz}", response_class=HTMLResponse)
def tela_empresa_consolidada(request: Request, raiz: str):
    """Visão geral da empresa: dados, estabelecimentos (matriz e filiais), inclusão de filial e quem tem acesso."""
    u = _usuario(request)
    with db.sessao() as s:
        empresas = servicos.estabelecimentos_da_raiz(s, raiz)
        if not empresas:
            raise HTTPException(404, "Empresa não encontrada")
        notas = _notas_completas(s)
        nomes = _nomes_municipios(empresas)
        linhas = [{"e": e, "notas": notas.get(e.id, 0), "cert": e.certificado, "municipio": nomes.get(e.cod_municipio)}
                  for e in empresas]
        usuarios = []
        if u.pode_editar:
            usuarios = list(s.scalars(select(models.Usuario).where(models.Usuario.papel == "admin")
                                      .order_by(models.Usuario.nome)))
            usuarios += list(s.scalars(select(models.Usuario).join(models.AcessoEmpresa)
                                       .where(models.AcessoEmpresa.raiz == raiz).order_by(models.Usuario.nome)))
        g = _Grupo(empresas)
        return _render(request, "grupo.html", e=g, grupo=g, base=f"/grupos/{raiz}", aba="empresa", linhas=linhas,
                       usuarios=usuarios, papeis=auth.PAPEIS, erro="", dados={"uf": g.uf}, **_locais(g.uf),
                       avisos=AVISOS.pop(f"grupo:{raiz}", []))


@app.post("/grupos/{raiz}/dados")
def salvar_dados_empresa(raiz: str, regime: str = Form(...)):
    """Regime de apuração é da pessoa jurídica: vale para todos os estabelecimentos."""
    if regime not in ("real", "presumido", "simples"):
        raise HTTPException(422, "Regime inválido")
    with db.sessao() as s:
        for e in servicos.estabelecimentos_da_raiz(s, raiz):
            e.regime = regime
    AVISOS.setdefault(f"grupo:{raiz}", []).append("Regime atualizado em todos os estabelecimentos.")
    return RedirectResponse(f"/grupos/{raiz}", status_code=303)


@app.post("/grupos/{raiz}/estabelecimentos")
def incluir_estabelecimento(request: Request, raiz: str, cnpj: str = Form(...), nome: str = Form(...),
                            uf: str = Form(...), municipio: str = Form(""), industria: bool = Form(False)):
    with db.sessao() as s:
        empresas = servicos.estabelecimentos_da_raiz(s, raiz)
        if not empresas:
            raise HTTPException(404, "Empresa não encontrada")
        try:
            if servicos.raiz_cnpj(cnpj) != raiz:
                raise ValueError(f"O CNPJ do estabelecimento precisa começar com a raiz da empresa ({raiz}).")
            e = _novo_estabelecimento(s, cnpj, nome, empresas[0].regime, uf, municipio, industria)
        except ValueError as erro:
            AVISOS.setdefault(f"grupo:{raiz}", []).append(f"Estabelecimento não incluído: {erro}")
            return RedirectResponse(f"/grupos/{raiz}#incluir", status_code=303)
        AVISOS.setdefault(f"grupo:{raiz}", []).append(f"Estabelecimento {e.nome} incluído.")
    return RedirectResponse(f"/grupos/{raiz}", status_code=303)


@app.get("/empresas/{empresa_id}", response_class=HTMLResponse)
def empresa(request: Request, empresa_id: int):
    with db.sessao() as s:
        e = _carregar(s, empresa_id)
        situacoes = dict(s.execute(select(models.DocumentoFiscal.situacao, func.count())
                                   .where(models.DocumentoFiscal.empresa_id == e.id)
                                   .group_by(models.DocumentoFiscal.situacao)).all())
        por_origem = s.execute(select(models.DocumentoFiscal.direcao, models.DocumentoFiscal.origem, func.count(),
                                      func.min(models.DocumentoFiscal.emissao), func.max(models.DocumentoFiscal.emissao))
                               .where(models.DocumentoFiscal.empresa_id == e.id,
                                      models.DocumentoFiscal.situacao == "completo")
                               .group_by(models.DocumentoFiscal.direcao, models.DocumentoFiscal.origem)).all()
        cob = cobertura.levantar(s, [e])[0]
        return _render(request, "empresa.html", e=e, premissas=servicos.premissas_da_empresa(e),
                       situacoes=situacoes, por_origem=por_origem, cobertura=cob,
                       alertas_cobertura=cobertura.alertas([cob]), avisos=AVISOS.pop(e.id, []), aba="geral",
                       **_locais(e.uf))


@app.post("/empresas/{empresa_id}/dados")
def salvar_dados(empresa_id: int, nome: str = Form(""), uf: str = Form(...), municipio: int = Form(...),
                 industria: bool = Form(False), manifestar_ciencia: bool = Form(False), ambiente_dfe: int = Form(1),
                 cbs_referencia: str = Form(""), ibs_uf_referencia: str = Form(""), ibs_mun_referencia: str = Form(""),
                 credito_fornecedor_simples_pct: str = Form(""), credito_fornecedor_mei_pct: str = Form(""),
                 credito_presumido_nao_contribuinte_pct: str = Form(""), repasse_is_revendedor_pct: str = Form(""),
                 aliquota_das_pct: str = Form(""), das_pis_cofins_pct: str = Form(""),
                 das_icms_iss_pct: str = Form("")):
    if ambiente_dfe not in (1, 2):
        raise HTTPException(422, "Ambiente inválido")
    with db.sessao() as s:
        e = _carregar(s, empresa_id)            # o regime é da empresa: muda na visão geral, para todos
        e.nome = nome.strip() or e.nome
        e.uf, e.cod_municipio, e.industria = uf.upper(), municipio, industria
        e.manifestar_ciencia, e.ambiente_dfe = manifestar_ciencia, ambiente_dfe
        try:
            servicos.atualizar_premissas(e, dict(
                cbs_referencia=cbs_referencia, ibs_uf_referencia=ibs_uf_referencia,
                ibs_mun_referencia=ibs_mun_referencia, credito_fornecedor_simples_pct=credito_fornecedor_simples_pct,
                credito_fornecedor_mei_pct=credito_fornecedor_mei_pct,
                credito_presumido_nao_contribuinte_pct=credito_presumido_nao_contribuinte_pct,
                repasse_is_revendedor_pct=repasse_is_revendedor_pct,
                aliquota_das_pct=aliquota_das_pct,
                das_pis_cofins_pct=das_pis_cofins_pct, das_icms_iss_pct=das_icms_iss_pct))
        except InvalidOperation:
            raise HTTPException(422, "Premissa com valor inválido")
    _avisar(empresa_id, "Dados e premissas salvos.")
    return _ir(empresa_id)


@app.post("/empresas/{empresa_id}/certificado")
def enviar_certificado(empresa_id: int, pfx: UploadFile = File(...), senha: str = Form("")):
    with db.sessao() as s:
        e = _carregar(s, empresa_id)
        try:
            cert = servicos.salvar_certificado(s, e, pfx.file.read(), senha)
            _avisar(empresa_id, f"Certificado de {cert.titular} gravado, válido até {cert.validade:%d/%m/%Y}.")
        except CertificadoInvalido as erro:
            _avisar(empresa_id, f"Certificado não aceito: {erro}")
    return _ir(empresa_id)


@app.post("/empresas/{empresa_id}/dfe")
async def sincronizar_dfe(empresa_id: int):
    def executar():
        with db.sessao() as s:
            return sincronizar(s, _carregar(s, empresa_id))

    r = await run_in_threadpool(executar)
    if r.executada:
        _avisar(empresa_id, f"DF-e: {r.completos} NF-e completas, {r.resumos} resumos, {r.cancelados} canceladas, "
                            f"{r.manifestados} ciências enviadas, {r.xml_obtidos} XML obtidos após ciência.")
    _avisar(empresa_id, *r.mensagens)
    return _ir(empresa_id)


@app.post("/empresas/{empresa_id}/xmls")
def importar_xmls(empresa_id: int, xmls: list[UploadFile] = File(...)):
    with db.sessao() as s:
        e = _carregar(s, empresa_id)
        r = servicos.importar_arquivos(s, e, [(f.filename or "arquivo.xml", f.file.read()) for f in xmls])
    _avisar(empresa_id, f"Importação: {r.novos} novas, {r.atualizados} completaram resumos, {r.ja_existentes} já "
                        f"existiam, {r.sem_participacao} sem participação da empresa, {len(r.rejeitados)} rejeitadas.",
            *r.rejeitados[:5])
    return _ir(empresa_id)


# --- Classificação -----------------------------------------------------------------------------------------------

def _chave_do_ajuste(escopo: str, gtin: str, codigo: str, ncm: str) -> str:
    if escopo == "ncm":
        return f"ncm:{ncm}"
    if escopo == "ean" and gtin:
        return f"ean:{gtin}"
    return f"cod:{codigo}"


# Base da tela de classificação só da última empresa aberta: os documentos ocupam muita memória.
_BASE_CLASSIFICACAO: dict[int, tuple] = {}


def _base_classificacao(s, e: models.Empresa):
    """Documentos e as peças da classificação do motor: anexos por NCM, pares do XML recusados e o que os
    fornecedores declaram por produto. Sem a calculadora a tela abre sem anexo e sem a checagem dos pares.
    Fica guardada enquanto as notas não mudam (ler os XMLs e consultar os anexos leva quase todo o tempo da tela):
    paginar, filtrar e salvar ajustes não relê as notas."""
    with _trava(("classificacao", e.id)):
        assinatura = _assinatura_das_notas(s, e)
        guardado = _BASE_CLASSIFICACAO.get(e.id)
        if guardado and guardado[0] == assinatura:
            return guardado[1]
        docs = servicos.documentos(s, e)
        try:
            anexos = anexos_por_ncm(calculadora, {it.ncm for d in docs for it in d.itens})
            incompativeis = xml_incompativeis(calculadora, {(it.ibscbs.cclasstrib, it.ncm) for d in docs
                                                             for it in d.itens if it.ibscbs and it.ibscbs.cclasstrib})
            completa = True
        except ErroCalculadora:
            anexos, incompativeis, completa = {}, set(), False
        entradas = (it for d in docs if d.direcao_para(e.cnpj) == "entrada" for it in d.itens)
        base = docs, anexos, incompativeis, declaracoes_fornecedores(entradas, incompativeis)
        _BASE_CLASSIFICACAO.clear()
        if completa:          # sem a calculadora não guarda: a próxima abertura tenta de novo
            _BASE_CLASSIFICACAO[e.id] = (assinatura, base)
        return base


def _produtos_classificacao(s, e: models.Empresa, ajustes: dict):
    """Produtos para revisão com a mesma classificação que o motor usa, e a lista de conflitos."""
    docs, anexos, incompativeis, declaracoes = _base_classificacao(s, e)
    premissas = servicos.premissas_da_empresa(e)
    aliquota = Decimal(str(premissas.cbs_referencia + premissas.ibs_uf_referencia + premissas.ibs_mun_referencia))
    produtos = classif.produtos(docs, e.cnpj, ajustes, anexos, incompativeis, consenso_fornecedores(declaracoes))
    return produtos, classif.conflitos(docs, e.cnpj, ajustes, anexos, declaracoes, aliquota)


PRODUTOS_POR_PAGINA = 100   # a tela inteira de uma loja grande passava de 15 mil linhas e travava o navegador


def _paginar(lista: list, pagina: int) -> dict:
    """Fatia da página pedida e os dados do rodapé de paginação (templates/_paginacao.html)."""
    paginas = max(1, -(-len(lista) // PRODUTOS_POR_PAGINA))
    pagina = min(max(pagina, 1), paginas)
    itens = lista[(pagina - 1) * PRODUTOS_POR_PAGINA:pagina * PRODUTOS_POR_PAGINA]
    return {"itens": itens, "pagina": pagina, "paginas": paginas, "filtrados": len(lista),
            "primeiro": (pagina - 1) * PRODUTOS_POR_PAGINA + 1, "ultimo": (pagina - 1) * PRODUTOS_POR_PAGINA + len(itens)}


def _bate_busca(busca: str, *campos) -> bool:
    return not busca or busca in " ".join(c for c in campos if c).lower()


@app.get("/empresas/{empresa_id}/classificacao", response_class=HTMLResponse)
def tela_classificacao(request: Request, empresa_id: int, q: str = "", padrao: bool = False, pagina: int = 1):
    with db.sessao() as s:
        e = _carregar(s, empresa_id)
        registros = {c.chave: c for c in s.scalars(select(models.ClassificacaoProduto)
                                                   .where(models.ClassificacaoProduto.empresa_id == e.id))}
        todos, conflitos = _produtos_classificacao(s, e, {k: (v.cst, v.cclasstrib) for k, v in registros.items()})
    busca = q.strip().lower()
    pag = _paginar([p for p in todos if (not padrao or p.origem == "padrao")
                    and _bate_busca(busca, p.gtin, *p.codigos, p.descricao, *p.ncms)], pagina)
    produtos = pag["itens"]
    validacoes = {}
    for p in produtos:
        reg = None
        if p.chave_manual:
            reg = next((registros[k] for k in servicos.formas_da_chave(p.chave_manual) if k in registros), None)
        validacoes[p.chave] = reg.validacao if reg else None
    try:
        situacoes = calculadora.situacoes_tributarias()
    except ErroCalculadora:
        situacoes = {}
    return _render(request, "classificacao.html", e=e, produtos=produtos, validacoes=validacoes,
                   situacoes=situacoes, sugestoes_ean=sum(1 for p in todos if p.sugestao_por_ean),
                   conflitos=conflitos, total_produtos=len(todos), pag=pag, q=q, padrao=padrao,
                   consulta=urlencode({"q": q, **({"padrao": 1} if padrao else {})}),
                   avisos=AVISOS.pop(e.id, []), aba="classificacao")


@app.post("/empresas/{empresa_id}/classificacao")
async def salvar_classificacoes(request: Request, empresa_id: int):
    form = await request.form()
    linhas = list(zip(form.getlist("gtin"), form.getlist("codigo"), form.getlist("ncm"), form.getlist("escopo"),
                      form.getlist("cst"), form.getlist("cclasstrib"), form.getlist("chave_atual")))

    def executar():
        salvos, problemas = 0, []
        with db.sessao() as s:
            e = _carregar(s, empresa_id)
            for gtin, codigo, ncm, escopo, cst, cct, chave_atual in linhas:
                chave = _chave_do_ajuste(escopo, gtin, codigo, ncm)
                if chave_atual and chave_atual != chave:
                    servicos.salvar_classificacao(s, e, chave_atual, "", "")
                if not cst.strip() and not cct.strip():
                    if chave_atual:
                        servicos.salvar_classificacao(s, e, chave_atual, "", "")
                    continue
                cst, cct = cst.strip().zfill(3), cct.strip().zfill(6)
                motivo = classif.validar(calculadora, ncm, cst, cct)
                try:
                    servicos.salvar_classificacao(s, e, chave, cst, cct, motivo)
                    salvos += 1
                    if motivo:
                        problemas.append(f"{chave}: {motivo}")
                except ValueError as erro:
                    problemas.append(str(erro))
                s.flush()
        return salvos, problemas

    salvos, problemas = await run_in_threadpool(executar)
    _avisar(empresa_id, f"{salvos} classificação(ões) gravada(s).", *problemas)
    return _ir(empresa_id, "/classificacao" + (f"?{request.url.query}" if request.url.query else ""))


@app.post("/empresas/{empresa_id}/classificacao/sugestoes-ean")
async def aplicar_sugestoes_ean(empresa_id: int):
    """Aceita, de uma vez, as sugestões vindas do cClassTrib que o fornecedor informou para o mesmo EAN."""
    def executar():
        aplicadas, problemas = 0, []
        with db.sessao() as s:
            e = _carregar(s, empresa_id)
            docs = _base_classificacao(s, e)[0]
            for p in classif.produtos(docs, e.cnpj, servicos.classificacoes(s, e)):
                if p.sugestao_por_ean and p.origem != "manual":
                    cst, cct = p.sugestao
                    motivo = classif.validar(calculadora, p.ncm, cst, cct)
                    servicos.salvar_classificacao(s, e, p.chave, cst, cct, motivo)
                    aplicadas += 1
                    if motivo:
                        problemas.append(f"EAN {p.gtin}: {motivo}")
        return aplicadas, problemas

    aplicadas, problemas = await run_in_threadpool(executar)
    _avisar(empresa_id, f"{aplicadas} sugestão(ões) por EAN aplicada(s) e validada(s).", *problemas)
    return _ir(empresa_id, "/classificacao")


@app.get("/empresas/{empresa_id}/classificacao.csv")
def exportar_classificacao(empresa_id: int):
    with db.sessao() as s:
        e = _carregar(s, empresa_id)
        produtos, _ = _produtos_classificacao(s, e, servicos.classificacoes(s, e))
    saida = io.StringIO()
    w = csv.writer(saida, delimiter=";")
    w.writerow(["chave", "cst", "cclasstrib", "descricao", "ean", "codigos", "ncm", "operacoes", "origem_atual",
                "em_uso", "sugestao"])
    for p in produtos:
        manual = p.origem == "manual"
        w.writerow([p.chave_manual or p.chave, p.cst if manual else "", p.cclasstrib if manual else "", p.descricao,
                    p.gtin, "|".join(p.codigos), "|".join(p.ncms), p.lados, p.origem, f"{p.cst}/{p.cclasstrib}",
                    "/".join(p.sugestao) if p.sugestao else ""])
    return Response(saida.getvalue().encode("utf-8-sig"), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="classificacao_{e.cnpj}.csv"'})


@app.get("/empresas/{empresa_id}/classificacao/conflitos.csv")
def exportar_conflitos(empresa_id: int):
    """Produtos em que a classificação usada diverge do anexo do NCM ou entre fornecedores, para o tributário revisar."""
    with db.sessao() as s:
        e = _carregar(s, empresa_id)
        _, conflitos = _produtos_classificacao(s, e, servicos.classificacoes(s, e))
    saida = io.StringIO()
    w = csv.writer(saida, delimiter=";")
    w.writerow(["chave", "ean", "descricao", "ncm", "tipo", "em_uso", "alternativa", "participacao_em_uso_pct",
                "valor_compra", "valor_venda_liquido", "cbs_ibs_a_mais_nas_vendas_2033"])
    for c in conflitos:
        w.writerow([c.chave, c.gtin, c.descricao, c.ncm, c.tipo, "/".join(c.em_uso), "/".join(c.alternativa),
                    str(c.participacao_pct).replace(".", ","), str(c.valor_compra).replace(".", ","),
                    str(c.valor_venda).replace(".", ","),
                    "" if c.impacto_vendas is None else str(c.impacto_vendas).replace(".", ",")])
    return Response(saida.getvalue().encode("utf-8-sig"), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="conflitos_{e.cnpj}.csv"'})


@app.post("/empresas/{empresa_id}/classificacao/csv")
def importar_classificacao(empresa_id: int, arquivo: UploadFile = File(...)):
    dados = ler_classificacoes(arquivo.file.read().decode("utf-8-sig"))
    with db.sessao() as s:
        e = _carregar(s, empresa_id)
        for chave, (cst, cct) in dados.items():
            servicos.salvar_classificacao(s, e, chave, cst, cct)
    _avisar(empresa_id, f"{len(dados)} classificação(ões) importada(s) do CSV (sem validação; salve na tela para validar).")
    return _ir(empresa_id, "/classificacao")


# --- Análise -----------------------------------------------------------------------------------------------------

def _periodo(inicio: str | None, fim: str | None) -> tuple[date | None, date | None]:
    try:
        return (date.fromisoformat(inicio) if inicio else None, date.fromisoformat(fim) if fim else None)
    except ValueError:
        raise HTTPException(422, "Data inválida (use AAAA-MM-DD)")


def _comparar_simples(empresa_id: int, e: models.Empresa, a, inicio: date | None, fim: date | None):
    if e.regime != "simples" or not a.itens:
        return None
    with db.sessao() as s:
        return servicos.comparar_simples(s, s.get(models.Empresa, empresa_id), calculadora, a, inicio, fim)


# Análises prontas, da usada há mais tempo para a mais recente. Cada uma ocupa centenas de MB: guardar uma por
# filtro de data, sem limite, esgotaria a memória da máquina.
_CACHE_ANALISES: OrderedDict[tuple, tuple] = OrderedDict()
_MAX_ANALISES_EM_CACHE = 4
_TRAVA_CACHE = threading.Lock()


def _do_cache(chave: tuple, assinatura: tuple):
    with _TRAVA_CACHE:
        guardado = _CACHE_ANALISES.get(chave)
        if not guardado or guardado[0] != assinatura:
            return None
        _CACHE_ANALISES.move_to_end(chave)
        return guardado[1]


def _guardar(chave: tuple, assinatura: tuple, analise):
    with _TRAVA_CACHE:
        _CACHE_ANALISES[chave] = (assinatura, analise)
        _CACHE_ANALISES.move_to_end(chave)
        while len(_CACHE_ANALISES) > _MAX_ANALISES_EM_CACHE:
            _CACHE_ANALISES.popitem(last=False)


_TRAVAS: dict[tuple, threading.Lock] = {}
_TRAVA_TRAVAS = threading.Lock()


def _trava(chave: tuple) -> threading.Lock:
    """Uma análise por vez para cada chave: cliques repetidos esperam o cálculo em andamento e pegam o resultado do
    cache, em vez de disparar em paralelo o mesmo cálculo de minutos."""
    with _TRAVA_TRAVAS:
        return _TRAVAS.setdefault(chave, threading.Lock())


def _assinatura_das_notas(s, e: models.Empresa) -> tuple:
    """Muda quando entram notas, NFC-e consolidadas, SPED ou perdas do Flex, ou quando muda a calculadora ou a sua
    base de regras."""
    D = models.DocumentoFiscal
    docs = (*s.execute(select(func.count(), func.max(D.id)).where(D.empresa_id == e.id)).one(),
            s.scalar(select(func.count()).where(D.empresa_id == e.id, D.situacao == "completo")))
    nfce = s.execute(select(func.count(), func.max(models.ConsolidadoNFCe.atualizado_em), func.sum(
        models.ConsolidadoNFCe.cupons)).where(models.ConsolidadoNFCe.empresa_id == e.id)).one()
    sped = s.execute(select(func.count(), func.max(models.EscrituracaoArquivo.importado_em))
                     .where(models.EscrituracaoArquivo.empresa_id == e.id)).one()
    raiz = servicos.raiz_cnpj(e.cnpj)                  # perdas do Flex e o EAN dos produtos (anulação de crédito)
    flex = (s.scalar(select(models.PerdasEstoque.atualizado_em).where(models.PerdasEstoque.raiz == raiz)),
            s.scalar(select(models.CadastroFlex.atualizado_em).where(models.CadastroFlex.raiz == raiz)))
    return (tuple(docs), tuple(nfce), tuple(sped), flex, settings.calculadora_url,
            calculadora.identificacao().get("versao_base"))  # nova base de regras (ex.: alíquotas publicadas)


def _assinatura_dos_dados(s, e: models.Empresa) -> tuple:
    """Muda sempre que notas, classificações ou premissas mudam — invalida o cache da análise."""
    classes = s.execute(select(func.count(), func.max(models.ClassificacaoProduto.atualizado_em))
                        .where(models.ClassificacaoProduto.empresa_id == e.id)).one()
    return (_assinatura_das_notas(s, e), tuple(classes), json.dumps(e.premissas or {}, sort_keys=True), e.regime,
            e.industria, e.uf, e.cod_municipio)


def _analise(empresa_id: int, inicio: date | None, fim: date | None):
    try:
        return _analise_sem_tratamento(empresa_id, inicio, fim)
    except CalculadoraIndisponivel:
        _garantir_calculadora_local()          # tenta subir a calculadora local uma vez
        try:
            return _analise_sem_tratamento(empresa_id, inicio, fim)
        except CalculadoraIndisponivel as erro:
            raise HTTPException(503, f"{erro}. A análise não foi feita para não calcular sem a calculadora oficial. "
                                     f"Inicie-a com: python -m app.cli calculadora executar") from erro


def _analise_sem_tratamento(empresa_id: int, inicio: date | None, fim: date | None):
    with db.sessao() as s:
        e = _carregar(s, empresa_id)
        chave = (empresa_id, inicio, fim)
        with _trava(chave):
            assinatura = _assinatura_dos_dados(s, e)
            a = _do_cache(chave, assinatura)
            if a is None:
                a = servicos.montar_analise(s, e, calculadora, inicio, fim)
                _guardar(chave, assinatura, a)
            return e, a


def _ano(ano: int | None, a) -> int:
    return ano if ano in a.premissas.anos else a.premissas.anos[0]


# Compras por fornecedor x produto de cada análise e ano: listas, pauta e Excel reaproveitam a mesma (no grupo, montar
# a lista percorre centenas de milhares de itens).
_CACHE_COMPRAS: OrderedDict[tuple, tuple] = OrderedDict()
_MAX_COMPRAS_EM_CACHE = 16


def _compras_do_ano(a, ano: int) -> list:
    chave = (id(a), ano)
    with _TRAVA_CACHE:
        guardado = _CACHE_COMPRAS.get(chave)
        if guardado and guardado[0] is a:
            _CACHE_COMPRAS.move_to_end(chave)
            return guardado[1]
    lista = negociacao.compras(a, ano)
    with _TRAVA_CACHE:
        _CACHE_COMPRAS[chave] = (a, lista)
        while len(_CACHE_COMPRAS) > _MAX_COMPRAS_EM_CACHE:
            _CACHE_COMPRAS.popitem(last=False)
    return lista


def _meses_de_compra(a) -> int:
    chave = (id(a), "meses")
    with _TRAVA_CACHE:
        guardado = _CACHE_COMPRAS.get(chave)
        if guardado and guardado[0] is a:
            return guardado[1]
    meses = negociacao.meses_de_compra(a)
    with _TRAVA_CACHE:
        _CACHE_COMPRAS[chave] = (a, meses)
    return meses


# --- Visão consolidada da pessoa jurídica (raiz do CNPJ) -----------------------------------------------------------

class _Grupo:
    """Fachada da pessoa jurídica para os templates: dados da matriz e a lista de estabelecimentos. Sem `id` —
    as telas analíticas montam os links com `base`, e o que é por estabelecimento (classificação) fica de fora."""

    def __init__(self, empresas: list[models.Empresa]):
        matriz = empresas[0]
        self.raiz = servicos.raiz_cnpj(matriz.cnpj)
        self.nome, self.regime, self.uf = matriz.nome, matriz.regime, matriz.uf
        self.estabelecimentos = empresas
        self.cnpj = f"raiz {self.raiz} · {len(empresas)} estabelecimento{'s' if len(empresas) > 1 else ''}"


def _analise_grupo(raiz: str, inicio: date | None, fim: date | None):
    try:
        return _analise_grupo_sem_tratamento(raiz, inicio, fim)
    except CalculadoraIndisponivel:
        _garantir_calculadora_local()          # tenta subir a calculadora local uma vez
        try:
            return _analise_grupo_sem_tratamento(raiz, inicio, fim)
        except CalculadoraIndisponivel as erro:
            raise HTTPException(503, f"{erro}. A análise não foi feita para não calcular sem a calculadora oficial. "
                                     f"Inicie-a com: python -m app.cli calculadora executar") from erro


def _analise_grupo_sem_tratamento(raiz: str, inicio: date | None, fim: date | None):
    with db.sessao() as s:
        empresas = servicos.estabelecimentos_da_raiz(s, raiz)
        if not empresas:
            raise HTTPException(404, "Nenhuma empresa com essa raiz de CNPJ")
        chave = ("grupo", raiz, inicio, fim)
        with _trava(chave):
            assinatura = tuple(_assinatura_dos_dados(s, e) for e in empresas)
            a = _do_cache(chave, assinatura)
            if a is None:
                a = servicos.montar_analise_grupo(s, empresas, calculadora, inicio, fim)
                _guardar(chave, assinatura, a)
            return _Grupo(empresas), a


# --- Fornecedores e produtos (negociação) --------------------------------------------------------------------------

def _pagina_fornecedores(request: Request, e, a, base: str, ano: int | None, inicio: str | None, fim: str | None,
                         regime: str, por_cnpj: bool = False, **extra):
    """Corpo comum da tela de fornecedores: `e` é a empresa ou a fachada do grupo e `base` o prefixo dos links.
    Por padrão, as filiais do mesmo fornecedor (raiz do CNPJ) aparecem juntas — é com a empresa que se negocia."""
    ano = _ano(ano, a)
    lista = negociacao.fornecedores(_compras_do_ano(a, ano), por_raiz=not por_cnpj)
    if regime:
        lista = [f for f in lista if f.regime == regime]
    meses = _meses_de_compra(a)
    return _render(request, "fornecedores.html", e=e, base=base, a=a, aba="fornecedores", ano=ano, fornecedores=lista,
                   inicio=inicio or "", fim=fim or "", regime=regime, meses=meses, fator_ano=Decimal(12) / meses,
                   por_cnpj=por_cnpj,
                   total_atual=sum((f.custo_atual for f in lista), negociacao.ZERO),
                   total_ano=sum((f.custo_precos_hoje_sem_is for f in lista), negociacao.ZERO),
                   total_is=sum((f.imposto_seletivo_precos_hoje for f in lista), negociacao.ZERO), **extra)


@app.get("/empresas/{empresa_id}/fornecedores", response_class=HTMLResponse)
async def tela_fornecedores(request: Request, empresa_id: int, ano: int | None = None, inicio: str | None = None,
                            fim: str | None = None, regime: str = "", por_cnpj: bool = False):
    di, df = _periodo(inicio, fim)
    e, a = await run_in_threadpool(_analise, empresa_id, di, df)
    return _pagina_fornecedores(request, e, a, f"/empresas/{empresa_id}", ano, inicio, fim, regime, por_cnpj)


def _pagina_fornecedor(request: Request, e, a, base: str, cnpj: str, ano: int | None, inicio: str | None,
                       fim: str | None, **extra):
    ano = _ano(ano, a)
    todas = _compras_do_ano(a, ano)
    do_fornecedor = sorted((c for c in todas if negociacao.do_fornecedor(cnpj, c.fornecedor)),
                           key=lambda c: -c.variacao_custo)
    if not do_fornecedor:
        raise HTTPException(404, "Fornecedor sem compras no período")
    resumo = negociacao.fornecedores(do_fornecedor, por_raiz=True)[0]
    return _render(request, "fornecedor.html", e=e, base=base, a=a, aba="fornecedores", ano=ano, f=resumo,
                   compras=do_fornecedor, inicio=inicio or "", fim=fim or "", **extra)


@app.get("/empresas/{empresa_id}/fornecedores/{cnpj}", response_class=HTMLResponse)
async def tela_fornecedor(request: Request, empresa_id: int, cnpj: str, ano: int | None = None,
                          inicio: str | None = None, fim: str | None = None):
    di, df = _periodo(inicio, fim)
    e, a = await run_in_threadpool(_analise, empresa_id, di, df)
    return _pagina_fornecedor(request, e, a, f"/empresas/{empresa_id}", cnpj, ano, inicio, fim)


def _pauta(a, cnpj: str, ano: int | None):
    """Dados da pauta de negociação de um fornecedor: resumo no ano, compras dele (maior volume primeiro), metas de
    cada ano da transição e o fator que leva o período a valores por ano."""
    ano = _ano(ano, a)
    do_fornecedor = sorted((c for c in _compras_do_ano(a, ano) if negociacao.do_fornecedor(cnpj, c.fornecedor)),
                           key=lambda c: -c.preco_nota_atual)
    if not do_fornecedor:
        raise HTTPException(404, "Fornecedor sem compras no período")
    meses = _meses_de_compra(a)
    fator = Decimal(12) / meses
    return {"ano": ano, "f": negociacao.fornecedores(do_fornecedor, por_raiz=True)[0], "compras": do_fornecedor,
            "meses": meses,
            "fator_ano": fator, "metas": negociacao.metas_por_ano(a, cnpj, fator),
            # IS estimado nos produtos que ele revende sem fabricar (repasse da premissa; 100% é o limite máximo)
            "is_revendedor": any(r.direcao == "entrada" and r.imposto_seletivo.startswith("embutido")
                                 and negociacao.do_fornecedor(cnpj, r.contraparte.cnpj) for r in a.itens)}


def _pagina_pauta(request: Request, e, a, base: str, cnpj: str, ano: int | None, inicio: str | None,
                  fim: str | None, **extra):
    return _render(request, "pauta.html", e=e, base=base, a=a, aba="fornecedores", inicio=inicio or "", fim=fim or "",
                   aliquotas=a.aliquotas_usadas, transicao=TRANSICAO,
                   creditos_sped=any("vêm do SPED" in t for t in a.alertas), **_pauta(a, cnpj, ano), **extra)


def _excel_pauta(a, cnpj: str, ano: int | None) -> Response:
    p = _pauta(a, cnpj, ano)
    buffer = io.BytesIO()
    exportar_pauta(p["f"], p["compras"], p["metas"], p["ano"], p["fator_ano"], p["meses"], a.periodo, buffer)
    return Response(buffer.getvalue(),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="pauta_{cnpj}_{p["ano"]}.xlsx"'})


@app.get("/empresas/{empresa_id}/fornecedores/{cnpj}/pauta", response_class=HTMLResponse)
async def tela_pauta(request: Request, empresa_id: int, cnpj: str, ano: int | None = None, inicio: str | None = None,
                     fim: str | None = None):
    di, df = _periodo(inicio, fim)
    e, a = await run_in_threadpool(_analise, empresa_id, di, df)
    return await run_in_threadpool(_pagina_pauta, request, e, a, f"/empresas/{empresa_id}", cnpj, ano, inicio, fim)


@app.get("/empresas/{empresa_id}/fornecedores/{cnpj}/pauta.xlsx")
async def excel_pauta(empresa_id: int, cnpj: str, ano: int | None = None, inicio: str | None = None,
                      fim: str | None = None):
    di, df = _periodo(inicio, fim)
    _, a = await run_in_threadpool(_analise, empresa_id, di, df)
    return await run_in_threadpool(_excel_pauta, a, cnpj, ano)


def _pagina_produtos(request: Request, e, a, base: str, ano: int | None, inicio: str | None, fim: str | None,
                     q: str = "", multi: bool = False, pagina: int = 1, **extra):
    ano = _ano(ano, a)
    lista = negociacao.produtos(a, _compras_do_ano(a, ano), ano)
    busca = q.strip().lower()
    pag = _paginar([p for p in lista if (not multi or (p.fornecedores or 0) > 1)
                    and _bate_busca(busca, p.gtin, *p.codigos, p.descricao, p.ncm)], pagina)
    consulta = urlencode({"ano": ano, "inicio": inicio or "", "fim": fim or "", "q": q, **({"multi": 1} if multi else {})})
    return _render(request, "produtos.html", e=e, base=base, a=a, aba="produtos", ano=ano, produtos=pag["itens"],
                   pag=pag, total_produtos=len(lista), q=q, multi=multi, consulta=consulta,
                   inicio=inicio or "", fim=fim or "", **extra)


@app.get("/empresas/{empresa_id}/produtos", response_class=HTMLResponse)
async def tela_produtos(request: Request, empresa_id: int, ano: int | None = None, inicio: str | None = None,
                        fim: str | None = None, q: str = "", multi: bool = False, pagina: int = 1):
    di, df = _periodo(inicio, fim)
    e, a = await run_in_threadpool(_analise, empresa_id, di, df)
    return _pagina_produtos(request, e, a, f"/empresas/{empresa_id}", ano, inicio, fim, q, multi, pagina)


def _classificacao_oficial(cclasstrib: str) -> dict:
    """Tratamento oficial da classificação e a fundamentação legal (calculadora); vazio sem a calculadora. O CST são
    os três primeiros dígitos do cClassTrib."""
    if not cclasstrib or not hasattr(calculadora, "indicadores_classificacao"):
        return {}
    try:
        return {"info": calculadora.indicadores_classificacao(cclasstrib),
                "fundamento": calculadora.fundamentacao(cclasstrib[:3], cclasstrib)}
    except (CalculadoraIndisponivel, ErroCalculadora):
        return {}


def _pagina_produto(request: Request, e, a, base: str, chave: str, ano: int | None, inicio: str | None,
                    fim: str | None, **extra):
    ano = _ano(ano, a)
    produto = next((p for p in negociacao.produtos(a, _compras_do_ano(a, ano), ano) if p.chave == chave), None)
    if not produto:
        raise HTTPException(404, "Produto sem movimento no período")
    compras = sorted(produto.compras, key=lambda c: (c.unidade, c.custo_unit_precos_hoje or 0))
    maior = max((max(c.custo_unit_atual or 0, c.custo_unit_precos_hoje or 0) for c in compras), default=0) or 1
    return _render(request, "produto.html", e=e, base=base, a=a, aba="produtos", ano=ano, p=produto, compras=compras,
                   maior=maior, inicio=inicio or "", fim=fim or "", oficial=_classificacao_oficial(produto.cclasstrib),
                   **extra)


@app.get("/empresas/{empresa_id}/produtos/{chave}", response_class=HTMLResponse)
async def tela_produto(request: Request, empresa_id: int, chave: str, ano: int | None = None,
                       inicio: str | None = None, fim: str | None = None):
    di, df = _periodo(inicio, fim)
    e, a = await run_in_threadpool(_analise, empresa_id, di, df)
    return _pagina_produto(request, e, a, f"/empresas/{empresa_id}", chave, ano, inicio, fim)


def _excel_negociacao(a, ano: int, nome_arquivo: str) -> Response:
    buffer = io.BytesIO()
    exportar_negociacao(_compras_do_ano(a, ano), ano, buffer)
    return Response(buffer.getvalue(),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{nome_arquivo}"'})


@app.get("/empresas/{empresa_id}/negociacao.xlsx")
async def excel_negociacao(empresa_id: int, ano: int | None = None, inicio: str | None = None,
                           fim: str | None = None):
    di, df = _periodo(inicio, fim)
    e, a = await run_in_threadpool(_analise, empresa_id, di, df)
    ano = _ano(ano, a)
    return _excel_negociacao(a, ano, f"negociacao_{e.cnpj}_{ano}.xlsx")


def _pagina_painel(request: Request, e, a, base: str, anos: str, inicio: str | None, fim: str | None, simples,
                   **extra):
    destaque = [int(x) for x in anos.split(",") if x.strip().isdigit() and int(x) in a.premissas.anos] or a.premissas.anos[-1:]
    resumo = agregacao.resumo(a)
    return _render(request, "painel.html", e=e, base=base, a=a, aba="analise", resumo=resumo, simples=simples,
                   grafico=linha_do_tempo(resumo) if a.itens else None, anos=destaque,
                   produtos=agregacao.por_produto(a)[:100], fornecedores=agregacao.por_fornecedor(a)[:100],
                   inicio=inicio or "", fim=fim or "", anos_texto=",".join(map(str, destaque)), **extra)


@app.get("/empresas/{empresa_id}/analise", response_class=HTMLResponse)
async def painel(request: Request, empresa_id: int, inicio: str | None = None, fim: str | None = None,
                 anos: str = "2027,2029,2033"):
    di, df = _periodo(inicio, fim)
    e, a = await run_in_threadpool(_analise, empresa_id, di, df)
    simples = await run_in_threadpool(_comparar_simples, empresa_id, e, a, di, df)
    return _pagina_painel(request, e, a, f"/empresas/{empresa_id}", anos, inicio, fim, simples)


def _excel_analise(a, simples, nome_arquivo: str) -> Response:
    buffer = io.BytesIO()
    exportar(a, buffer, {"Simples x regular": simples} if simples else None)
    return Response(buffer.getvalue(),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{nome_arquivo}"'})


@app.get("/empresas/{empresa_id}/analise/excel")
async def baixar_excel(empresa_id: int, inicio: str | None = None, fim: str | None = None):
    di, df = _periodo(inicio, fim)
    e, a = await run_in_threadpool(_analise, empresa_id, di, df)
    simples = await run_in_threadpool(_comparar_simples, empresa_id, e, a, di, df)
    return _excel_analise(a, simples, f"reforma_{e.cnpj}.xlsx")


# --- Grupo: as mesmas telas analíticas sobre a análise consolidada da pessoa jurídica ------------------------------

@app.get("/grupos/{raiz}/analise", response_class=HTMLResponse)
async def painel_grupo(request: Request, raiz: str, inicio: str | None = None, fim: str | None = None,
                       anos: str = "2027,2029,2033"):
    di, df = _periodo(inicio, fim)
    g, a = await run_in_threadpool(_analise_grupo, raiz, di, df)
    # Sem comparação com o Simples: o regime é uma condição de cada estabelecimento, não do grupo.
    return _pagina_painel(request, g, a, f"/grupos/{raiz}", anos, inicio, fim, simples=None, grupo=g)


@app.get("/grupos/{raiz}/analise/excel")
async def baixar_excel_grupo(raiz: str, inicio: str | None = None, fim: str | None = None):
    di, df = _periodo(inicio, fim)
    _, a = await run_in_threadpool(_analise_grupo, raiz, di, df)
    return _excel_analise(a, None, f"reforma_grupo_{raiz}.xlsx")


@app.get("/grupos/{raiz}/fornecedores", response_class=HTMLResponse)
async def tela_fornecedores_grupo(request: Request, raiz: str, ano: int | None = None, inicio: str | None = None,
                                  fim: str | None = None, regime: str = "", por_cnpj: bool = False):
    di, df = _periodo(inicio, fim)
    g, a = await run_in_threadpool(_analise_grupo, raiz, di, df)
    return _pagina_fornecedores(request, g, a, f"/grupos/{raiz}", ano, inicio, fim, regime, por_cnpj, grupo=g)


@app.get("/grupos/{raiz}/fornecedores/{cnpj}", response_class=HTMLResponse)
async def tela_fornecedor_grupo(request: Request, raiz: str, cnpj: str, ano: int | None = None,
                                inicio: str | None = None, fim: str | None = None):
    di, df = _periodo(inicio, fim)
    g, a = await run_in_threadpool(_analise_grupo, raiz, di, df)
    return _pagina_fornecedor(request, g, a, f"/grupos/{raiz}", cnpj, ano, inicio, fim, grupo=g)


@app.get("/grupos/{raiz}/fornecedores/{cnpj}/pauta", response_class=HTMLResponse)
async def tela_pauta_grupo(request: Request, raiz: str, cnpj: str, ano: int | None = None, inicio: str | None = None,
                           fim: str | None = None):
    di, df = _periodo(inicio, fim)
    g, a = await run_in_threadpool(_analise_grupo, raiz, di, df)
    return await run_in_threadpool(_pagina_pauta, request, g, a, f"/grupos/{raiz}", cnpj, ano, inicio, fim, grupo=g)


@app.get("/grupos/{raiz}/fornecedores/{cnpj}/pauta.xlsx")
async def excel_pauta_grupo(raiz: str, cnpj: str, ano: int | None = None, inicio: str | None = None,
                            fim: str | None = None):
    di, df = _periodo(inicio, fim)
    _, a = await run_in_threadpool(_analise_grupo, raiz, di, df)
    return await run_in_threadpool(_excel_pauta, a, cnpj, ano)


@app.get("/grupos/{raiz}/produtos", response_class=HTMLResponse)
async def tela_produtos_grupo(request: Request, raiz: str, ano: int | None = None, inicio: str | None = None,
                              fim: str | None = None, q: str = "", multi: bool = False, pagina: int = 1):
    di, df = _periodo(inicio, fim)
    g, a = await run_in_threadpool(_analise_grupo, raiz, di, df)
    return _pagina_produtos(request, g, a, f"/grupos/{raiz}", ano, inicio, fim, q, multi, pagina, grupo=g)


@app.get("/grupos/{raiz}/produtos/{chave}", response_class=HTMLResponse)
async def tela_produto_grupo(request: Request, raiz: str, chave: str, ano: int | None = None,
                             inicio: str | None = None, fim: str | None = None):
    di, df = _periodo(inicio, fim)
    g, a = await run_in_threadpool(_analise_grupo, raiz, di, df)
    return _pagina_produto(request, g, a, f"/grupos/{raiz}", chave, ano, inicio, fim, grupo=g)


# --- Revisão de cadastro (código de tributação × NCM no Flex) ----------------------------------------------------

_CACHE_CADASTRO: dict[str, tuple[tuple, tuple]] = {}
_CACHE_EVIDENCIAS: dict[str, tuple[int, object]] = {}
_CALCULANDO: set[str] = set()


def _analise_pronta(raiz: str, empresas):
    """A análise do grupo no período padrão, se já está calculada (não calcula: leva minutos). Sem ela, começa o
    cálculo em segundo plano e devolve None."""
    with db.sessao() as s:
        assinatura = tuple(_assinatura_dos_dados(s, e) for e in empresas)
    a = _do_cache(("grupo", raiz, None, None), assinatura)
    if a is None and settings.aquecer_analises and raiz not in _CALCULANDO:
        def calcular():
            try:
                _analise_grupo(raiz, None, None)
            except Exception:  # noqa: BLE001 — sem a análise, a revisão segue sem a evidência dos fornecedores
                log.exception("Não foi possível preparar a análise do grupo %s", raiz)
            finally:
                _CALCULANDO.discard(raiz)
        _CALCULANDO.add(raiz)
        threading.Thread(target=calcular, daemon=True).start()
    return a


def _evidencias(raiz: str, empresas):
    a = _analise_pronta(raiz, empresas)
    if a is None:
        return None
    guardado = _CACHE_EVIDENCIAS.get(raiz)
    if not guardado or guardado[0] != id(a):
        guardado = (id(a), relatorio_cadastro.Evidencias.das_compras(a.itens, raiz))
        _CACHE_EVIDENCIAS[raiz] = guardado
    return guardado[1]


def _revisao_cadastro(raiz: str):
    """(revisão, cadastro, quando foi lido, primeira e última competência das vendas), ou None sem cadastro. Refeita
    só quando o cadastro do Flex, as NFC-e ou a evidência das notas de compra mudam."""
    with db.sessao() as s:
        empresas = servicos.estabelecimentos_da_raiz(s, raiz)
        if not empresas:
            raise HTTPException(404, "Empresa não encontrada")
        C = models.ConsolidadoNFCe
        lido_em = s.scalar(select(models.CadastroFlex.atualizado_em).where(models.CadastroFlex.raiz == raiz))
        nfce = s.execute(select(func.count(), func.max(C.atualizado_em))
                         .where(C.empresa_id.in_([e.id for e in empresas]))).one()
    if lido_em is None:
        return None
    evidencias = _evidencias(raiz, empresas)
    assinatura = (lido_em, *nfce, id(evidencias) if evidencias else None)
    guardado = _CACHE_CADASTRO.get(raiz)
    if guardado and guardado[0] == assinatura:
        return guardado[1]
    with db.sessao() as s:
        cadastro, lido_em = servicos.cadastro_flex(s, raiz)
        vendas, de, ate, eans = servicos.vendas_nfce_por_codigo(s, raiz)
    resultado = (relatorio_cadastro.revisar(cadastro, vendas, evidencias=evidencias, eans=eans), cadastro, lido_em,
                 de, ate)
    _CACHE_CADASTRO[raiz] = (assinatura, resultado)
    return resultado


def _descricoes_ncm(ncms) -> dict[str, str | None]:
    """NCM -> descrição oficial (None: não existe). Sem a calculadora, fica de fora (a tela segue sem descrição)."""
    if not hasattr(calculadora, "descricao_ncm"):
        return {}
    ncms = sorted({n for n in ncms if n and len(n) == 8})

    def buscar(ncm):
        try:
            return ncm, calculadora.descricao_ncm(ncm)
        except (CalculadoraIndisponivel, ErroCalculadora):
            return ncm, ""
    with ThreadPoolExecutor(max_workers=8) as pool:
        return {n: d for n, d in pool.map(buscar, ncms) if d != ""}


def _linhas_cadastro(r, situacao: str, q: str, sem_venda: bool, corrigidos: set[str] | None = None) -> list:
    busca = q.strip().lower()
    return [l for l in r.linhas if (not situacao or l.situacao == situacao) and (sem_venda or l.venda)
            and (corrigidos is None or l.codigo in corrigidos)
            and _bate_busca(busca, l.codigo, l.descricao, l.ncm, l.trib, l.grupo, l.ean)]


def _formulario_correcao(l, indice) -> dict:
    """Valores de partida do formulário de correção: corrigir o NCM (para o do código, ou o sugerido) ou o código
    (para o mais usado do NCM do produto, ou o sugerido)."""
    s = l.sugestao
    ncm_sugerido = s.ncm if s and s.ncm != l.ncm else (l.ncm_do_codigo or "")
    trib_sugerido = s.trib if s and s.trib != l.trib else (indice.para_o_ncm(l.ncm, l.trib)[0] or "")
    corrige = l.corrige(s.ncm, s.trib) if s else ("ncm" if l.ncm_do_codigo else "codigo")
    ncms = {l.ncm, l.ncm_do_codigo or "", ncm_sugerido}
    codigos = sorted({c for n in ncms if n for c in indice.codigos_do(n)})
    return {"ncm_sugerido": ncm_sugerido, "trib_sugerido": trib_sugerido, "corrige": corrige or "ncm",
            "codigos": [(c, indice.descricao(c)) for c in codigos]}


@app.get("/grupos/{raiz}/cadastro", response_class=HTMLResponse)
async def tela_revisao_cadastro(request: Request, raiz: str, situacao: str = "", q: str = "", sem_venda: bool = False,
                                corrigidos: bool = False, pagina: int = 1):
    resultado = await run_in_threadpool(_revisao_cadastro, raiz)
    with db.sessao() as s:
        g = _Grupo(servicos.estabelecimentos_da_raiz(s, raiz))
        correcoes = servicos.correcoes_cadastro(s, raiz)
    ctx = dict(e=g, grupo=g, base=f"/grupos/{raiz}", aba="cadastro", situacoes=relatorio_cadastro.SITUACOES,
               situacao=situacao if situacao in relatorio_cadastro.SITUACOES else "", q=q, sem_venda=sem_venda,
               corrigidos=corrigidos, conexao_flex=bool(settings.flex_erp_url),
               avisos=AVISOS.pop(f"cadastro:{raiz}", []))
    if resultado is None:
        return _render(request, "cadastro.html", r=None, **ctx)
    r, cadastro, lido_em, de, ate = resultado
    produtos = {p.codigo: p for p in cadastro.produtos}
    aplicadas = {c for c, x in correcoes.items() if c in produtos and (produtos[c].ncm, produtos[c].trib) == (x.ncm, x.trib)}
    pendentes = {c: x for c, x in correcoes.items() if c not in aplicadas}
    filtradas = _linhas_cadastro(r, ctx["situacao"], q, sem_venda or corrigidos, set(pendentes) if corrigidos else None)
    pag = _paginar(filtradas, pagina)
    descricoes = await run_in_threadpool(_descricoes_ncm, [n for l in pag["itens"] for n in
                                                           (l.ncm, l.ncm_do_codigo, l.sugestao and l.sugestao.ncm)]
                                         + [x.ncm for x in pendentes.values()])
    relatorio_cadastro.completar_pela_tabela(pag["itens"], descricoes)
    alta = [l for l in _linhas_cadastro(r, ctx["situacao"], q, sem_venda)
            if l.sugestao and l.sugestao.confianca == "alta" and l.codigo not in correcoes]
    consulta = urlencode({k: v for k, v in (("situacao", ctx["situacao"]), ("q", q),
                                            ("sem_venda", "1" if sem_venda else ""),
                                            ("corrigidos", "1" if corrigidos else "")) if v})
    return _render(request, "cadastro.html", r=r, lido_em=lido_em, vendas_de=de, vendas_ate=ate, pag=pag,
                   total_produtos=len(r.linhas), consulta=consulta, correcoes=pendentes, aplicadas=len(aplicadas),
                   descricoes=descricoes, sugestoes_alta=len(alta), formatar_ncm=relatorio_cadastro.formatar_ncm,
                   formularios={l.codigo: _formulario_correcao(l, r.indice) for l in pag["itens"]},
                   pagina=pag["pagina"], **ctx)


@app.get("/grupos/{raiz}/cadastro.xlsx")
async def excel_revisao_cadastro(raiz: str, situacao: str = "", q: str = "", sem_venda: bool = False):
    resultado = await run_in_threadpool(_revisao_cadastro, raiz)
    if resultado is None:
        raise HTTPException(404, "Cadastro do Flex ainda não importado")
    r, _, lido_em, de, ate = resultado
    filtrada = relatorio_cadastro.Revisao(_linhas_cadastro(r, situacao, q, sem_venda), r.ativos, r.venda_total,
                                          r.por_situacao)
    buffer = io.BytesIO()
    relatorio_cadastro.exportar(filtrada, buffer, "Revisão de cadastro — código de tributação × NCM",
                                f"Cadastro do Flex de {lido_em:%d/%m/%Y %H:%M}; venda pelas NFC-e de {de} a {ate}.")
    return Response(buffer.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="revisao_cadastro_{raiz}.xlsx"'})


def _volta_cadastro(raiz: str, volta: str, codigo: str = "") -> RedirectResponse:
    """De volta à página da revisão de onde veio o formulário (só a consulta da própria tela)."""
    consulta = volta if all(c.isalnum() or c in "=&_-%+." for c in volta) else ""
    return RedirectResponse(f"/grupos/{raiz}/cadastro?{consulta}" + (f"#p{codigo}" if codigo else ""), status_code=303)


def _corrigir(raiz: str, r, cadastro, codigo: str, ncm: str, trib: str, origem: str, motivo: str,
              usuario: str) -> tuple[list[str], list[str]]:
    produto = next((p for p in cadastro.produtos if p.codigo == codigo), None)
    if produto is None:
        return [f"O produto {codigo} não está no cadastro do Flex lido."], []
    ncm, trib = servicos.so_digitos(ncm), trib.strip()
    descricao = calculadora.descricao_ncm if hasattr(calculadora, "descricao_ncm") else None
    if descricao and len(ncm) == 8:
        try:
            descricao(ncm)                       # a consulta fica no cache; sem a calculadora, o NCM não é conferido
        except (CalculadoraIndisponivel, ErroCalculadora):
            descricao = None
    erros, avisos = relatorio_cadastro.validar_correcao(produto, ncm, trib, r.indice, descricao)
    if not erros:
        with db.sessao() as s:
            servicos.gravar_correcao_cadastro(s, raiz, produto, ncm, trib, origem, motivo, usuario)
    return erros, avisos


@app.post("/grupos/{raiz}/cadastro/correcoes")
async def salvar_correcao_cadastro(request: Request, raiz: str, codigo: str = Form(...), ncm: str = Form(""),
                                   trib: str = Form(""), origem: str = Form("manual"), motivo: str = Form(""),
                                   volta: str = Form("")):
    resultado = await run_in_threadpool(_revisao_cadastro, raiz)
    if resultado is None:
        raise HTTPException(404, "Cadastro do Flex ainda não importado")
    r, cadastro, *_ = resultado
    erros, avisos = await run_in_threadpool(_corrigir, raiz, r, cadastro, codigo, ncm, trib,
                                            "sugestão" if origem == "sugestao" else "manual", motivo,
                                            _usuario(request).nome)
    mensagens = AVISOS.setdefault(f"cadastro:{raiz}", [])
    if erros:
        mensagens.append(f"Correção do produto {codigo} não gravada: " + " ".join(erros))
    else:
        mensagens.append(f"Correção do produto {codigo} gravada." + (" " + " ".join(avisos) if avisos else ""))
    return _volta_cadastro(raiz, volta, codigo)


@app.post("/grupos/{raiz}/cadastro/correcoes/{codigo}/excluir")
def excluir_correcao_cadastro(raiz: str, codigo: str, volta: str = Form("")):
    with db.sessao() as s:
        C = models.CorrecaoCadastro
        apagadas = s.execute(delete(C).where(C.raiz == raiz, C.codigo == codigo)).rowcount
    if apagadas:
        AVISOS.setdefault(f"cadastro:{raiz}", []).append(f"Correção do produto {codigo} desfeita.")
    return _volta_cadastro(raiz, volta, codigo)


@app.post("/grupos/{raiz}/cadastro/correcoes/sugestoes")
async def aceitar_sugestoes_cadastro(request: Request, raiz: str, situacao: str = Form(""), q: str = Form(""),
                                     sem_venda: bool = Form(False)):
    """Grava como correção as sugestões de confiança alta do filtro atual que ainda não têm correção."""
    resultado = await run_in_threadpool(_revisao_cadastro, raiz)
    if resultado is None:
        raise HTTPException(404, "Cadastro do Flex ainda não importado")
    r, cadastro, *_ = resultado
    with db.sessao() as s:
        ja = set(servicos.correcoes_cadastro(s, raiz))
    usuario = _usuario(request).nome
    gravadas, recusadas = 0, 0
    for l in _linhas_cadastro(r, situacao, q, sem_venda):
        if l.sugestao and l.sugestao.confianca == "alta" and l.codigo not in ja:
            erros, _ = await run_in_threadpool(_corrigir, raiz, r, cadastro, l.codigo, l.sugestao.ncm, l.sugestao.trib,
                                               "sugestão", l.sugestao.motivo, usuario)
            gravadas, recusadas = gravadas + (not erros), recusadas + bool(erros)
    AVISOS.setdefault(f"cadastro:{raiz}", []).append(
        f"{gravadas} sugestão(ões) de confiança alta gravada(s) como correção."
        + (f" {recusadas} não passaram na conferência (NCM ou código inexistente) e ficaram de fora." if recusadas else ""))
    consulta = urlencode({k: v for k, v in (("situacao", situacao), ("q", q), ("sem_venda", "1" if sem_venda else ""))
                          if v})
    return _volta_cadastro(raiz, consulta)


@app.get("/grupos/{raiz}/cadastro/correcoes.xlsx")
async def excel_correcoes_cadastro(raiz: str):
    """As correções ainda não aplicadas no Flex, no formato para importar (código interno, NCM, código tributário)."""
    resultado = await run_in_threadpool(_revisao_cadastro, raiz)
    with db.sessao() as s:
        correcoes = servicos.correcoes_cadastro(s, raiz)
    produtos = {p.codigo: p for p in resultado[1].produtos} if resultado else {}
    pendentes = [c for c in correcoes.values()
                 if not (c.codigo in produtos and (produtos[c.codigo].ncm, produtos[c.codigo].trib) == (c.ncm, c.trib))]
    buffer = io.BytesIO()
    relatorio_cadastro.exportar_correcoes(pendentes, buffer, f"Correções de cadastro para o Flex — {len(pendentes)} "
                                                             f"produto(s), gerado em {date.today():%d/%m/%Y}")
    return Response(buffer.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="correcoes_cadastro_{raiz}_{date.today():%Y%m%d}.xlsx"'})


@app.post("/grupos/{raiz}/cadastro/atualizar")
def atualizar_cadastro_flex(raiz: str):
    """Lê de novo o cadastro direto do banco do ERP (RTP_FLEX_ERP_URL)."""
    from app.ingest import cadastro_flex
    from app.ingest.flex_banco import ErroFonte, FonteFlex

    with db.sessao() as s:
        empresas = servicos.estabelecimentos_da_raiz(s, raiz)
        if not empresas:
            raise HTTPException(404, "Empresa não encontrada")
        if not settings.flex_erp_url:
            AVISOS.setdefault(f"cadastro:{raiz}", []).append(
                "A conexão de leitura com o banco do Flex ainda não está configurada (RTP_FLEX_ERP_URL).")
            return RedirectResponse(f"/grupos/{raiz}/cadastro", status_code=303)
        try:
            with FonteFlex(url_erp=settings.flex_erp_url) as fonte:
                cadastro = cadastro_flex.ler_do_banco(fonte, empresas[0].uf)
        except (ErroFonte, ValueError) as erro:
            AVISOS.setdefault(f"cadastro:{raiz}", []).append(f"Cadastro não atualizado: {erro}")
            return RedirectResponse(f"/grupos/{raiz}/cadastro", status_code=303)
        servicos.gravar_cadastro_flex(s, raiz, cadastro, "banco")
    AVISOS.setdefault(f"cadastro:{raiz}", []).append(f"Cadastro do Flex atualizado: {len(cadastro.produtos)} produtos.")
    return RedirectResponse(f"/grupos/{raiz}/cadastro", status_code=303)


@app.get("/grupos/{raiz}/negociacao.xlsx")
async def excel_negociacao_grupo(raiz: str, ano: int | None = None, inicio: str | None = None,
                                 fim: str | None = None):
    di, df = _periodo(inicio, fim)
    _, a = await run_in_threadpool(_analise_grupo, raiz, di, df)
    ano = _ano(ano, a)
    return _excel_negociacao(a, ano, f"negociacao_grupo_{raiz}_{ano}.xlsx")


# --- Apuração assistida (API da Receita) -------------------------------------------------------------------------

@app.get("/empresas/{empresa_id}/apuracao", response_class=HTMLResponse)
def tela_apuracao(request: Request, empresa_id: int, pa_inicio: str = "", pa_fim: str = ""):
    with db.sessao() as s:
        e = _carregar(s, empresa_id)
        solicitacoes = list(s.scalars(select(models.SolicitacaoApuracao)
                                      .where(models.SolicitacaoApuracao.empresa_id == e.id)
                                      .order_by(models.SolicitacaoApuracao.criado_em.desc()).limit(20)))
        conc = conciliacao.conciliar(s, e, pa_inicio or None, pa_fim or None)
        return _render(request, "apuracao.html", e=e, aba="apuracao", credencial=apuracao.credencial(s, e),
                       solicitacoes=solicitacoes,
                       uso={t: apuracao.solicitacoes_hoje(s, e, t) for t in ("debitos", "creditos")},
                       limite=settings.apuracao_limite_diario, url_publica=settings.url_publica,
                       resumo=conc.resumo(), linhas=conc.linhas[:500], total_linhas=len(conc.linhas),
                       pa_inicio=pa_inicio, pa_fim=pa_fim, avisos=AVISOS.pop(e.id, []))


@app.post("/empresas/{empresa_id}/apuracao/credencial")
def salvar_credencial_apuracao(empresa_id: int, client_id: str = Form(...), client_secret: str = Form(...),
                               ambiente: str = Form("prr")):
    with db.sessao() as s:
        try:
            apuracao.salvar_credencial(s, _carregar(s, empresa_id), client_id, client_secret, ambiente)
            _avisar(empresa_id, "Credencial da API de apuração gravada (cifrada).")
        except ValueError as erro:
            _avisar(empresa_id, str(erro))
    return _ir(empresa_id, "/apuracao")


@app.post("/empresas/{empresa_id}/apuracao/solicitar")
async def solicitar_apuracao(empresa_id: int, tipo: str = Form(...)):
    def executar():
        with db.sessao() as s:
            sol = apuracao.solicitar(s, _carregar(s, empresa_id), tipo)
            return sol.estado, sol.mensagem
    try:
        estado, mensagem = await run_in_threadpool(executar)
        _avisar(empresa_id, f"Solicitação de {tipo}: {estado}. {mensagem}".strip())
    except (ErroApuracao, ValueError) as erro:
        _avisar(empresa_id, str(erro))
    return _ir(empresa_id, "/apuracao")


@app.post("/empresas/{empresa_id}/apuracao/verificar")
async def verificar_apuracao(empresa_id: int):
    def executar():
        with db.sessao() as s:
            return apuracao.verificar_pendentes(s, _carregar(s, empresa_id))
    try:
        _avisar(empresa_id, *await run_in_threadpool(executar))
    except ErroApuracao as erro:
        _avisar(empresa_id, str(erro))
    return _ir(empresa_id, "/apuracao")


@app.post("/empresas/{empresa_id}/apuracao/importar")
def importar_apuracao(empresa_id: int, arquivos: list[UploadFile] = File(...)):
    with db.sessao() as s:
        e = _carregar(s, empresa_id)
        for f in arquivos:
            try:
                n = apuracao.processar_arquivo(s, e, json.loads(f.file.read().decode("utf-8-sig")))
                _avisar(empresa_id, f"{f.filename}: {n} registro(s) importado(s).")
            except (ValueError, KeyError, AttributeError) as erro:
                _avisar(empresa_id, f"{f.filename}: arquivo não reconhecido ({erro}).")
    return _ir(empresa_id, "/apuracao")


@app.head("/webhooks/apuracao-cbs/{token}")
def webhook_validacao(token: str):
    """A Receita valida a urlRetorno com HEAD antes de aceitar a solicitação."""
    with db.sessao() as s:
        existe = s.scalar(select(models.SolicitacaoApuracao.id).where(models.SolicitacaoApuracao.token_webhook == token))
    return Response(status_code=200 if existe else 404)


@app.post("/webhooks/apuracao-cbs/{token}")
async def webhook_apuracao(token: str, request: Request):
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(400, "JSON inválido")
    if not isinstance(payload, dict):
        raise HTTPException(400, "JSON inválido")

    def executar():
        with db.sessao() as s:
            return apuracao.receber_webhook(s, token, payload)
    try:
        aceito = await run_in_threadpool(executar)
    except ErroApuracao:
        log.exception("Webhook de apuração: falha ao processar")
        raise HTTPException(503, "Falha temporária")  # não-2xx: a Receita tenta de novo
    if not aceito:
        raise HTTPException(404)
    return {"recebido": True}


@app.get("/saude")
def saude():
    try:
        return {"ok": True, "calculadora": calculadora.versao(), "agendador_dfe": settings.dfe_agendador}
    except ErroCalculadora as erro:
        return {"ok": False, "erro": str(erro)}

