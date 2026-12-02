import argparse
import logging
import sys
import warnings
from pathlib import Path

# Define STA (Single-Threaded Apartment) antes de importar módulos que carregam pywinauto/COM
if not hasattr(sys, "coinit_flags"):
    sys.coinit_flags = 2
warnings.filterwarnings("ignore", message=".*Apply externally defined coinit_flags.*")

TOOLS_DIR = Path(__file__).resolve().parent
ROOT_DIR = TOOLS_DIR.parent
SRC_DIR = ROOT_DIR / "src"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.login_govbr import CDP_PORT, conectar_playwright_cdp, porta_em_uso
from src.perfil_esocial import garantir_pagina_esocial, trocar_perfil_cnpj
from src.solicitacao_eventos import abrir_pagina_solicitacao, solicitar_todos_eventos_periodo


def _configurar_logger():
    logger = logging.getLogger("RoboESocial")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
    logger.addHandler(handler)


def main():
    _configurar_logger()

    parser = argparse.ArgumentParser(
        description="Testa o fluxo de solicitação de eventos para um CNPJ no Chrome já autenticado via CDP."
    )
    parser.add_argument("--cnpj", required=True, help="CNPJ representado (com ou sem pontuação).")
    parser.add_argument("--data-inicio", required=True, help="Data inicial no formato DD/MM/AAAA.")
    parser.add_argument(
        "--hora-inicio",
        default=None,
        help="Hora inicial HH:MM (minutos de 10 em 10). Usada apenas quando data-inicio == data-fim (padrão: 00:00).",
    )
    parser.add_argument("--data-fim", required=True, help="Data final no formato DD/MM/AAAA.")
    parser.add_argument(
        "--hora-fim",
        default=None,
        help="Hora final HH:MM (minutos de 10 em 10). Usada apenas quando data-inicio == data-fim (padrão: 23:50).",
    )
    parser.add_argument("--porta", type=int, default=CDP_PORT, help=f"Porta CDP do Chrome (padrão: {CDP_PORT}).")
    parser.add_argument(
        "--nao-salvar",
        action="store_true",
        help="Preenche o formulário inteiro mas não clica no botão Salvar (modo simulação).",
    )
    args = parser.parse_args()

    if not porta_em_uso(args.porta):
        print(
            f"[ERRO] Nenhuma instância do Chrome encontrada na porta CDP {args.porta}.\n"
            "Execute 'python main.py' primeiro e conclua o login com certificado."
        )
        sys.exit(1)

    playwright_mgr, _browser, context, page = conectar_playwright_cdp(
        porta_cdp=args.porta,
        slow_mo_ms=300,
        tentativas=3,
    )

    try:
        pagina_esocial = garantir_pagina_esocial(context, page)
        perfil = trocar_perfil_cnpj(pagina_esocial, cnpj=args.cnpj)
        abrir_pagina_solicitacao(pagina_esocial)
        resultado = solicitar_todos_eventos_periodo(
            page=pagina_esocial,
            data_inicio=args.data_inicio,
            data_fim=args.data_fim,
            hora_inicio=args.hora_inicio,
            hora_fim=args.hora_fim,
            salvar=not args.nao_salvar,
        )
        resultado["cnpj"] = perfil["cnpj_formatado"]
        resultado["razao_social"] = perfil["razao_social"]
        print("\n[RESULTADO]", resultado)
    finally:
        # Mantém o Chrome aberto e logado para novos testes
        playwright_mgr.stop()


if __name__ == "__main__":
    main()
