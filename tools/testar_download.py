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

from src.download_eventos import (
    abrir_pagina_consulta,
    baixar_solicitacoes_disponiveis,
    executar_consulta_todas_solicitacoes,
)
from src.login_govbr import CDP_PORT, conectar_playwright_cdp, porta_em_uso
from src.perfil_esocial import garantir_pagina_esocial, normalizar_cnpj, trocar_perfil_cnpj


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
        description="Testa o fluxo de consulta e download de eventos no Chrome já autenticado via CDP."
    )
    parser.add_argument(
        "--cnpj",
        default=None,
        help="CNPJ representado (opcional: se omitido, consulta o empregador já ativo na sessão).",
    )
    parser.add_argument(
        "--pasta",
        default="downloads",
        help="Pasta de destino para salvar os arquivos baixados (padrão: downloads/).",
    )
    parser.add_argument(
        "--limite",
        type=int,
        default=None,
        help="Quantidade máxima de arquivos para baixar/listar neste teste (ex.: --limite 2).",
    )
    parser.add_argument(
        "--nao-baixar",
        action="store_true",
        help="Consulta e percorre as páginas listando os disponíveis, mas não clica no download.",
    )
    parser.add_argument("--porta", type=int, default=CDP_PORT, help=f"Porta CDP do Chrome (padrão: {CDP_PORT}).")
    args = parser.parse_args()

    if not porta_em_uso(args.porta):
        print(
            f"[ERRO] Nenhuma instância do Chrome encontrada na porta CDP {args.porta}.\n"
            "Execute 'python main.py' primeiro e conclua o login com certificado."
        )
        sys.exit(1)

    pasta_destino = Path(args.pasta)
    if args.cnpj:
        cnpj_digitos, _ = normalizar_cnpj(args.cnpj)
        pasta_destino = pasta_destino / cnpj_digitos

    playwright_mgr, _browser, context, page = conectar_playwright_cdp(
        porta_cdp=args.porta,
        slow_mo_ms=300,
        tentativas=3,
    )

    try:
        pagina_esocial = garantir_pagina_esocial(context, page)
        if args.cnpj:
            trocar_perfil_cnpj(pagina_esocial, cnpj=args.cnpj)

        abrir_pagina_consulta(pagina_esocial)
        tem_tabela = executar_consulta_todas_solicitacoes(pagina_esocial)
        if not tem_tabela:
            print("\n[RESULTADO] Nenhuma solicitação encontrada para este empregador.")
            return

        resumo = baixar_solicitacoes_disponiveis(
            page=pagina_esocial,
            pasta_destino=pasta_destino,
            baixar=not args.nao_baixar,
            limite_downloads=args.limite,
        )
        print("\n[RESULTADO]")
        print(f"  Páginas percorridas:        {resumo['paginas_percorridas']}")
        print(f"  Disponíveis encontrados:    {resumo['total_disponiveis_encontrados']}")
        print(f"  Arquivos baixados:          {resumo['total_baixados']}")
        if resumo["arquivos"]:
            print("  Caminhos salvos:")
            for arq in resumo["arquivos"]:
                print(f"    - {arq}")
    finally:
        # Mantém o Chrome aberto e logado para novos testes
        playwright_mgr.stop()


if __name__ == "__main__":
    main()
