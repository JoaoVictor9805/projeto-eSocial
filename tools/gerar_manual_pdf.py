# -*- coding: utf-8 -*-
"""
Gera o Guia de Uso em PDF a partir do README.md usando Playwright.

Uso padrão:
    python tools/gerar_manual_pdf.py
    python tools/gerar_manual_pdf.py --input README.md --output dist/Guia_de_Uso_Robo_ESocial.pdf
"""

from __future__ import annotations

import argparse
import html
import re
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_INPUT = ROOT_DIR / "README.md"
DEFAULT_OUTPUT = ROOT_DIR / "dist" / "Guia_de_Uso_Robo_ESocial.pdf"

CSS_TEMPLATE = r"""
@page {
    size: A4;
    margin: 16mm 18mm 20mm 18mm;
}
* {
    box-sizing: border-box;
}
body {
    font-family: "Calibri", "Segoe UI", Arial, sans-serif;
    color: #2D3748;
    line-height: 1.5;
    font-size: 10pt;
    margin: 0;
    padding: 0;
}
.title-container {
    text-align: center;
    margin-top: 2px;
    margin-bottom: 16px;
}
h1.main-title {
    color: #1F4E78;
    font-size: 20pt;
    font-weight: bold;
    letter-spacing: 0.3px;
    margin: 0 0 6px 0;
}
.subtitle {
    color: #5A6A80;
    font-size: 10.5pt;
    margin: 0 0 12px 0;
}
hr {
    border: 0;
    border-top: 1.2px solid #CBD5E0;
    margin: 14px 0;
}
h2 {
    color: #1F4E78;
    font-size: 13pt;
    font-weight: bold;
    margin-top: 20px;
    margin-bottom: 9px;
    border-bottom: 1px solid #E2E8F0;
    padding-bottom: 4px;
    break-after: avoid;
    page-break-after: avoid;
}
h3 {
    color: #2B5B84;
    font-size: 11pt;
    font-weight: bold;
    margin-top: 14px;
    margin-bottom: 6px;
    break-after: avoid;
    page-break-after: avoid;
}
p {
    margin-top: 0;
    margin-bottom: 8px;
    text-align: justify;
}
ul, ol {
    margin-top: 4px;
    margin-bottom: 10px;
    padding-left: 20px;
}
li {
    margin-bottom: 5px;
    text-align: justify;
}
code {
    font-family: "Consolas", "Courier New", monospace;
    background-color: #EDF2F7;
    color: #1A365D;
    padding: 1px 4px;
    border-radius: 3px;
    font-size: 9pt;
}
pre {
    background-color: #F7FAFC;
    border: 1px solid #CBD5E0;
    border-left: 4px solid #1F4E78;
    border-radius: 4px;
    padding: 10px 12px;
    margin: 8px 0 12px 0;
    overflow-x: auto;
    break-inside: avoid;
}
pre code {
    background: transparent;
    padding: 0;
    font-size: 9pt;
}
blockquote {
    background-color: #F0F5FA;
    border-left: 4px solid #1F4E78;
    margin: 10px 0;
    padding: 8px 12px;
    color: #2D3748;
}
table {
    width: 100%;
    border-collapse: collapse;
    margin: 10px 0 14px 0;
    font-size: 9.5pt;
}
th, td {
    border: 1px solid #CBD5E0;
    padding: 6px 8px;
    text-align: left;
    vertical-align: top;
}
th {
    background-color: #1F4E78;
    color: #FFFFFF;
    font-weight: bold;
}
tr:nth-child(even) td {
    background-color: #F7FAFC;
}
"""


def _formatar_inline(texto: str) -> str:
    """Converte formatação inline Markdown (código, negrito, itálico, links) em HTML seguro."""
    placeholders: dict[str, str] = {}

    def _salvar_code(match: re.Match[str]) -> str:
        chave = f"\x00CODE{len(placeholders)}\x00"
        placeholders[chave] = f"<code>{html.escape(match.group(1))}</code>"
        return chave

    texto_sem_code = re.sub(r"`([^`]+)`", _salvar_code, texto)
    escapado = html.escape(texto_sem_code)
    escapado = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', escapado)
    escapado = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escapado)
    escapado = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", escapado)

    for chave, valor in placeholders.items():
        escapado = escapado.replace(html.escape(chave), valor)
    return escapado


def markdown_para_html(md_texto: str) -> str:
    """Converte o conteúdo Markdown do README.md em um documento HTML A4 estilizado."""
    linhas = md_texto.replace("\r\n", "\n").split("\n")
    blocos: list[str] = []
    i = 0
    titulo_principal_processado = False

    def _fechar_lista(tipo: str | None, itens: list[str]) -> None:
        if tipo and itens:
            blocos.append(f"<{tipo}>\n" + "\n".join(itens) + f"\n</{tipo}>")

    while i < len(linhas):
        linha = linhas[i]
        stripped = linha.strip()

        if not stripped:
            i += 1
            continue

        # Bloco de código cercado (```)
        if stripped.startswith("```"):
            i += 1
            codigo_linhas: list[str] = []
            while i < len(linhas) and not linhas[i].strip().startswith("```"):
                codigo_linhas.append(linhas[i])
                i += 1
            i += 1
            blocos.append(f"<pre><code>{html.escape(chr(10).join(codigo_linhas))}</code></pre>")
            continue

        # Linha horizontal
        if re.match(r"^-{3,}$|^\*{3,}$", stripped):
            blocos.append("<hr>")
            i += 1
            continue

        # Títulos
        m_h = re.match(r"^(#{1,3})\s+(.+)$", stripped)
        if m_h:
            nivel = len(m_h.group(1))
            conteudo = _formatar_inline(m_h.group(2).strip())
            if nivel == 1 and not titulo_principal_processado:
                titulo_principal_processado = True
                subtitulo = ""
                if i + 1 < len(linhas) and not linhas[i + 1].strip():
                    j = i + 2
                else:
                    j = i + 1
                if j < len(linhas) and linhas[j].strip() and not re.match(r"^[#>*`\-\d|]", linhas[j].strip()):
                    subtitulo = f'<p class="subtitle">{_formatar_inline(linhas[j].strip())}</p>'
                    i = j + 1
                else:
                    i += 1
                blocos.append(
                    f'<div class="title-container"><h1 class="main-title">{conteudo}</h1>{subtitulo}</div>'
                )
                continue
            blocos.append(f"<h{nivel}>{conteudo}</h{nivel}>")
            i += 1
            continue

        # Tabela Markdown
        if stripped.startswith("|") and i + 1 < len(linhas) and re.match(r"^\|[\s:\-|]+\|$", linhas[i + 1].strip()):
            headers = [c.strip() for c in stripped.strip("|").split("|")]
            i += 2
            rows_html: list[str] = []
            while i < len(linhas) and linhas[i].strip().startswith("|"):
                cols = [c.strip() for c in linhas[i].strip().strip("|").split("|")]
                tds = "".join(f"<td>{_formatar_inline(c)}</td>" for c in cols)
                rows_html.append(f"<tr>{tds}</tr>")
                i += 1
            ths = "".join(f"<th>{_formatar_inline(h)}</th>" for h in headers)
            blocos.append(
                f"<table><thead><tr>{ths}</tr></thead><tbody>{''.join(rows_html)}</tbody></table>"
            )
            continue

        # Listas (com suporte a sub-itens simples)
        if re.match(r"^[-*]\s+", stripped) or re.match(r"^\d+\.\s+", stripped):
            tipo_lista = "ol" if re.match(r"^\d+\.\s+", stripped) else "ul"
            itens: list[str] = []
            while i < len(linhas):
                atual = linhas[i]
                atual_s = atual.strip()
                if not atual_s:
                    break
                m_ul = re.match(r"^(\s*)[-*]\s+(.+)$", atual)
                m_ol = re.match(r"^(\s*)\d+\.\s+(.+)$", atual)
                if m_ul and tipo_lista == "ul":
                    itens.append(f"<li>{_formatar_inline(m_ul.group(2))}</li>")
                elif m_ol and tipo_lista == "ol":
                    itens.append(f"<li>{_formatar_inline(m_ol.group(2))}</li>")
                elif (m_ul or m_ol) and len((m_ul or m_ol).group(1)) >= 2 and itens:
                    texto_sub = (m_ul or m_ol).group(2)
                    itens[-1] = itens[-1][:-5] + f"<br>• {_formatar_inline(texto_sub)}</li>"
                else:
                    break
                i += 1
            _fechar_lista(tipo_lista, itens)
            continue

        # Citação
        if stripped.startswith(">"):
            citacao: list[str] = []
            while i < len(linhas) and linhas[i].strip().startswith(">"):
                citacao.append(_formatar_inline(linhas[i].strip().lstrip(">").strip()))
                i += 1
            blocos.append(f"<blockquote>{'<br>'.join(citacao)}</blockquote>")
            continue

        # Parágrafo comum
        paragrafo: list[str] = []
        while i < len(linhas):
            atual_s = linhas[i].strip()
            if not atual_s or re.match(r"^(#{1,3}\s+|```|[-*]\s+|\d+\.\s+|>\s*|-{3,}$|\|)", atual_s):
                break
            paragrafo.append(_formatar_inline(atual_s))
            i += 1
        if paragrafo:
            blocos.append(f"<p>{' '.join(paragrafo)}</p>")

    corpo = "\n".join(blocos)
    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="UTF-8">
<style>{CSS_TEMPLATE}</style>
</head>
<body>
{corpo}
</body>
</html>
"""


def gerar_pdf_de_markdown(caminho_md: Path, caminho_pdf: Path) -> Path:
    """Converte o arquivo Markdown informado em PDF na pasta de saída."""
    md_texto = caminho_md.read_text(encoding="utf-8")
    html_conteudo = markdown_para_html(md_texto)
    caminho_pdf.parent.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception:
            browser = p.chromium.launch(channel="chrome")
        try:
            page = browser.new_page()
            page.set_content(html_conteudo, wait_until="load")
            page.pdf(
                path=str(caminho_pdf),
                format="A4",
                print_background=True,
                display_header_footer=True,
                header_template='<div style="font-size:8px;width:100%;text-align:right;color:#718096;padding-right:18mm;">Robô eSocial — Manual do Usuário</div>',
                footer_template='<div style="font-size:8px;width:100%;text-align:center;color:#718096;">Página <span class="pageNumber"></span> de <span class="totalPages"></span></div>',
                margin={"top": "18mm", "right": "18mm", "bottom": "20mm", "left": "18mm"},
            )
        finally:
            browser.close()

    return caminho_pdf


def main() -> None:
    parser = argparse.ArgumentParser(description="Gera PDF do Guia de Uso a partir do README.md.")
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT, help="Caminho do README.md")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="Caminho do PDF de saída")
    args = parser.parse_args()

    pdf_gerado = gerar_pdf_de_markdown(args.input.resolve(), args.output.resolve())
    print(f"PDF gerado com sucesso: {pdf_gerado}")


if __name__ == "__main__":
    main()
