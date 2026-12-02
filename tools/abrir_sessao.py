import argparse
import logging
import sys
import warnings
from pathlib import Path

# Define STA (Single-Threaded Apartment) antes de qualquer biblioteca COM/pywinauto ser importada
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

from src.login_govbr import (
    CERTIFICADO_PADRAO,
    URL_LOGIN,
    autenticar_com_certificado,
    fechar_navegador,
)


def _configurar_logger() -> logging.Logger:
    logger = logging.getLogger("RoboESocial")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = logging.Formatter(
        fmt="[%(asctime)s] [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)
    return logger


def main():
    logger = _configurar_logger()

    parser = argparse.ArgumentParser(
        description="Abre o Chrome, realiza login Gov.br com certificado e mantém a sessão aberta para inspeção/testes via CDP."
    )
    parser.add_argument(
        "-c",
        "--certificado",
        default=CERTIFICADO_PADRAO,
        help=f"Razão social, CNPJ/CPF ou nome completo do certificado (padrão: {CERTIFICADO_PADRAO})",
    )
    parser.add_argument(
        "-u",
        "--url",
        default=URL_LOGIN,
        help=f"URL inicial de acesso (padrão: {URL_LOGIN})",
    )
    parser.add_argument(
        "--fechar-ao-final",
        action="store_true",
        help="Fecha o navegador automaticamente após confirmar o certificado.",
    )
    args = parser.parse_args()

    logger.info("=" * 70)
    logger.info("eSOCIAL - SESSÃO ABERTA PARA INSPEÇÃO / TESTES CDP")
    logger.info(f"URL Alvo:    {args.url}")
    logger.info(f"Certificado: {args.certificado or 'Padrão'}")
    logger.info("=" * 70)

    resultado = autenticar_com_certificado(
        cert_alvo=args.certificado,
        url_login=args.url,
    )

    if resultado.sucesso:
        logger.info(
            f"[SUCESSO] {resultado.mensagem} (Certificado: {resultado.certificado_resolvido or 'Padrão'})"
        )
        if args.fechar_ao_final:
            fechar_navegador()
        elif sys.stdin.isatty():
            try:
                input(
                    "\nSessão aberta na porta CDP 9222! Use 'python tools\\inspecionar_tela.py --nome <tela>' em outro terminal.\n"
                    "Pressione ENTER aqui apenas quando quiser encerrar este script..."
                )
            except (EOFError, KeyboardInterrupt):
                pass
    else:
        logger.error(f"[FALHA - {resultado.status}] {resultado.mensagem}")
        sys.exit(1)


if __name__ == "__main__":
    main()
