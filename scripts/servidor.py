"""Sobe o RTP sem janela, aberto para a rede interna (porta 8000), com log em dados/logs/servidor.log.

Usado pela tarefa agendada "RTP - servidor" (no PC do escritório, ao entrar no Windows; na VM, ao ligar a máquina).
À mão:
    .venv\\Scripts\\python scripts\\servidor.py [--host 127.0.0.1] [--porta 8000]
--host 127.0.0.1 (ou RTP_HOST) deixa o servidor só para esta máquina: é o caso da VM, onde quem atende a internet é o
túnel da Cloudflare, que chega por 127.0.0.1 e informa o IP do usuário (o uvicorn só confia nesse aviso vindo de
127.0.0.1). --porta (ou RTP_PORTA) muda a porta.
"""
import argparse
import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
os.chdir(RAIZ)
sys.path.insert(0, str(RAIZ))

parser = argparse.ArgumentParser(description="Servidor do RTP")
parser.add_argument("--host", default=os.getenv("RTP_HOST", "0.0.0.0"))
parser.add_argument("--porta", type=int, default=int(os.getenv("RTP_PORTA", "8000")))
args = parser.parse_args()

(RAIZ / "dados" / "logs").mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[RotatingFileHandler(RAIZ / "dados" / "logs" / "servidor.log", maxBytes=5_000_000, backupCount=3,
                                  encoding="utf-8")])

import uvicorn  # noqa: E402

uvicorn.run("app.api.main:app", host=args.host, port=args.porta, log_config=None)
