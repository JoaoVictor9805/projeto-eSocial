import argparse
import re
import sys
import warnings
from datetime import datetime
from pathlib import Path
from typing import Any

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

PASTA_SAIDA_PADRAO = TOOLS_DIR / "inspecoes"

# Script JavaScript executado dentro de cada frame do navegador via `frame.evaluate()`.
# Roda em uma única chamada por frame para evitar dezenas de idas e vindas pela rede CDP.
_JS_COLETAR_ELEMENTOS = """
() => {
    const ehVisivel = (el) => {
        const style = window.getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') {
            return false;
        }
        const rect = el.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0;
    };

    const limpar = (txt, limite = 120) => {
        if (!txt) return '';
        return String(txt).replace(/\\s+/g, ' ').trim().slice(0, limite);
    };

    const seletor = [
        'button',
        'a',
        'input',
        'select',
        'textarea',
        '[role="button"]',
        '[role="link"]',
        '[role="menuitem"]',
        '[role="tab"]',
        '[onclick]'
    ].join(', ');

    const elementos = [];
    for (const el of document.querySelectorAll(seletor)) {
        if (!ehVisivel(el)) continue;

        const tag = el.tagName.toLowerCase();
        if (tag === 'input' && (el.type || '').toLowerCase() === 'hidden') continue;

        elementos.push({
            tag,
            id: el.id || '',
            name: el.getAttribute('name') || '',
            type: el.getAttribute('type') || '',
            role: el.getAttribute('role') || '',
            ariaLabel: el.getAttribute('aria-label') || '',
            placeholder: el.getAttribute('placeholder') || '',
            title: el.getAttribute('title') || '',
            value: (tag === 'input' && ['button', 'submit', 'reset'].includes((el.type || '').toLowerCase()))
                ? (el.value || '')
                : '',
            href: tag === 'a' ? limpar(el.getAttribute('href'), 140) : '',
            text: limpar(el.innerText || el.textContent, 100),
            inTable: Boolean(el.closest('table')),
            outerHTML: limpar(el.outerHTML, 260)
        });
    }

    const tabelas = [];
    for (const tbl of document.querySelectorAll('table')) {
        if (!ehVisivel(tbl)) continue;
        const headers = Array.from(tbl.querySelectorAll('thead th, tr:first-child th'))
            .map(th => limpar(th.innerText, 50))
            .filter(Boolean);

        const primeiraLinhaDados = tbl.querySelector('tbody tr') || tbl.querySelector('tr:nth-child(2)');
        const amostraCelulas = primeiraLinhaDados
            ? Array.from(primeiraLinhaDados.querySelectorAll('td')).map(td => limpar(td.innerText, 60))
            : [];

        tabelas.push({
            id: tbl.id || '',
            totalLinhasBody: tbl.querySelectorAll('tbody tr').length,
            headers,
            amostraPrimeiraLinha: amostraCelulas
        });
    }

    return { elementos, tabelas };
}
"""


def _selecionar_aba(pages: list[Any], indice_aba: int | None) -> tuple[int, Any]:
    """Escolhe a aba alvo da inspeção (por índice explícito ou priorizando URL do eSocial)."""
    if not pages:
        raise RuntimeError("Nenhuma aba aberta foi encontrada no contexto do navegador.")

    if indice_aba is not None:
        if indice_aba < 0 or indice_aba >= len(pages):
            raise IndexError(f"Índice de aba {indice_aba} inválido. Abas disponíveis: 0 a {len(pages) - 1}.")
        return indice_aba, pages[indice_aba]

    for idx, aba in enumerate(pages):
        url_lower = (aba.url or "").lower()
        if "esocial" in url_lower and not url_lower.startswith("chrome"):
            return idx, aba

    return len(pages) - 1, pages[-1]


def _coletar_aria_snapshot(frame: Any) -> str:
    """Extrai a árvore de acessibilidade do `body` do frame usando Playwright `aria_snapshot()`."""
    try:
        if frame.locator("body").count() == 0:
            return "(Frame sem elemento <body>)"
        snapshot = frame.locator("body").aria_snapshot(timeout=5000)
        return snapshot.strip() or "(Árvore de acessibilidade vazia)"
    except Exception as exc:
        return f"(Não foi possível capturar aria_snapshot: {exc})"


def _coletar_elementos_frame(frame: Any) -> dict[str, Any]:
    """Executa `_JS_COLETAR_ELEMENTOS` no frame para obter elementos interativos e tabelas."""
    try:
        return frame.evaluate(_JS_COLETAR_ELEMENTOS)
    except Exception as exc:
        return {"erro": str(exc), "elementos": [], "tabelas": []}


def _formatar_elemento(idx: int, el: dict[str, Any]) -> list[str]:
    """Formata um elemento HTML coletado em linhas legíveis para o relatório."""
    atributos = []
    for chave in ("id", "name", "type", "role", "ariaLabel", "placeholder", "title", "value", "href"):
        valor = el.get(chave)
        if valor:
            atributos.append(f"{chave}={valor!r}")
    if el.get("inTable"):
        atributos.append("dentro_de_tabela=True")

    cabecalho = f"  [{idx}] <{el.get('tag')}> texto={el.get('text', '')!r}"
    if atributos:
        cabecalho += " | " + " ".join(atributos)

    return [cabecalho, f"       HTML: {el.get('outerHTML', '')}"]


def _formatar_relatorio(pages: list[Any], aba_idx: int, page: Any, dados_frames: list[dict[str, Any]]) -> str:
    """Monta o relatório completo em texto com abas, frames, ARIA e elementos HTML."""
    agora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        titulo_aba = page.title()
    except Exception:
        titulo_aba = "(indisponível)"

    linhas = [
        "=" * 80,
        f"INSPEÇÃO DE TELA eSOCIAL - {agora}",
        f"Aba selecionada [{aba_idx}]: {titulo_aba}",
        f"URL: {page.url}",
        "=" * 80,
        "",
        "--- ABAS ABERTAS NO NAVEGADOR ---",
    ]

    for i, aba in enumerate(pages):
        marcador = " <-- ATIVA NA INSPEÇÃO" if i == aba_idx else ""
        try:
            aba_titulo = aba.title()
        except Exception:
            aba_titulo = "(sem título)"
        linhas.append(f"  [{i}] {aba_titulo} | {aba.url}{marcador}")

    for info in dados_frames:
        linhas.extend([
            "",
            "-" * 80,
            f"FRAME [{info['indice']}] | principal={info['principal']} | name={info['name']!r} | url={info['url']}",
            "-" * 80,
            "",
            "[1] ÁRVORE DE ACESSIBILIDADE (Playwright aria_snapshot):",
            info["aria"],
            "",
            "[2] ELEMENTOS INTERATIVOS VISÍVEIS:",
        ])

        dom = info["dom"]
        if dom.get("erro"):
            linhas.append(f"  (Erro ao inspecionar DOM do frame: {dom['erro']})")
            continue

        elementos = dom.get("elementos", [])
        if not elementos:
            linhas.append("  (Nenhum elemento interativo visível encontrado neste frame)")
        else:
            for idx_el, el in enumerate(elementos, start=1):
                linhas.extend(_formatar_elemento(idx_el, el))

        tabelas = dom.get("tabelas", [])
        if tabelas:
            linhas.append("")
            linhas.append("[3] TABELAS VISÍVEIS:")
            for idx_tbl, tbl in enumerate(tabelas, start=1):
                linhas.append(
                    f"  Tabela {idx_tbl} (id={tbl.get('id')!r}, linhas_tbody={tbl.get('totalLinhasBody')}):"
                )
                linhas.append(f"    Cabeçalhos: {tbl.get('headers')}")
                linhas.append(f"    Amostra 1ª linha: {tbl.get('amostraPrimeiraLinha')}")

    return "\n".join(linhas) + "\n"


def _salvar_relatorio(conteudo: str, nome_tela: str) -> Path:
    """Salva o relatório gerado na pasta `tools/inspecoes/` com timestamp e nome sanitizado."""
    PASTA_SAIDA_PADRAO.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    nome_limpo = re.sub(r"[^a-zA-Z0-9_-]+", "_", nome_tela.strip()).strip("_") or "tela"
    caminho = PASTA_SAIDA_PADRAO / f"{timestamp}_{nome_limpo}.txt"
    caminho.write_text(conteudo, encoding="utf-8")
    return caminho


def inspecionar(porta: int, indice_aba: int | None, nome_tela: str, salvar_arquivo: bool) -> int:
    """Conecta via CDP ao Chrome aberto, extrai metadados da tela e desconecta sem fechar o navegador."""
    if not porta_em_uso(porta):
        print(
            f"[ERRO] Nenhuma instância do Chrome encontrada na porta CDP {porta}.\n"
            "Execute 'python main.py' primeiro e conclua o login com certificado antes de inspecionar."
        )
        return 1

    # slow_mo_ms=0 evita o atraso padrão de 500ms em cada comando de leitura do Playwright.
    playwright_mgr, _browser, context, _page = conectar_playwright_cdp(
        porta_cdp=porta,
        slow_mo_ms=0,
        tentativas=3,
    )

    try:
        pages = context.pages
        aba_idx, page = _selecionar_aba(pages, indice_aba)

        dados_frames = []
        for idx_frame, frame in enumerate(page.frames):
            # Ignora iframes auxiliares vazios (about:blank sem elementos) para manter o relatório limpo.
            dom = _coletar_elementos_frame(frame)
            if frame.url == "about:blank" and not dom.get("elementos") and not dom.get("tabelas"):
                continue

            dados_frames.append({
                "indice": idx_frame,
                "principal": frame == page.main_frame,
                "name": frame.name,
                "url": frame.url,
                "aria": _coletar_aria_snapshot(frame),
                "dom": dom,
            })

        relatorio = _formatar_relatorio(pages, aba_idx, page, dados_frames)
        print(relatorio)

        if salvar_arquivo:
            caminho_salvo = _salvar_relatorio(relatorio, nome_tela)
            print(f"\n[OK] Relatório salvo em: {caminho_salvo}")

        return 0
    finally:
        # Encerra apenas o cliente Playwright local; NÃO chama fechar_navegador(), mantendo o Chrome aberto.
        playwright_mgr.stop()


def main():
    parser = argparse.ArgumentParser(
        description="Inspetor de telas do eSocial conectado ao Chrome já autenticado via CDP."
    )
    parser.add_argument(
        "-n",
        "--nome",
        default="tela",
        help="Nome identificador da tela para o arquivo salvo em tools/inspecoes/ (ex.: home, solicitacao, downloads).",
    )
    parser.add_argument(
        "-a",
        "--aba",
        type=int,
        default=None,
        help="Índice da aba do Chrome para inspecionar (padrão: detecta automaticamente a aba do eSocial).",
    )
    parser.add_argument(
        "-p",
        "--porta",
        type=int,
        default=CDP_PORT,
        help=f"Porta CDP do Chrome em execução (padrão: {CDP_PORT}).",
    )
    parser.add_argument(
        "--sem-arquivo",
        action="store_true",
        help="Apenas exibe o relatório no terminal sem gravar arquivo na pasta inspecoes/.",
    )
    args = parser.parse_args()

    codigo = inspecionar(
        porta=args.porta,
        indice_aba=args.aba,
        nome_tela=args.nome,
        salvar_arquivo=not args.sem_arquivo,
    )
    sys.exit(codigo)


if __name__ == "__main__":
    main()
