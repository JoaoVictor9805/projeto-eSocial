import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError

from src.perfil_esocial import (
    GovBrIndisponivelError,
    PortalInstabilidadeError,
    TRECHOS_MODAL_ERRO_PORTAL,
    abrir_submenu_download,
    coletar_erro_visivel,
    verificar_modal_erro_portal,
)

logger = logging.getLogger("RoboESocial")

# Seletores mapeados da tela Download -> Consulta
SEL_SUBMENU_CONSULTA = 'a[href="/portal/download/Pedido/Consulta"]'
URL_CONSULTA_REGEX = re.compile(r".*/portal/download/pedido/consulta.*", re.IGNORECASE)

SEL_TIPO_CONSULTA = "#TipoConsulta"
SEL_BTN_CONSULTAR = 'input[type="submit"][value="Consultar"]'
SEL_TABELA_SOLICITACOES = "#DataTables_Table_0"
SEL_PAGINA_ATUAL = "#DataTables_Table_0_paginate a.paginate_button.current"
SEL_BOTAO_PROXIMA_PAGINA = "#DataTables_Table_0_next"

SITUACAO_DISPONIVEL = "Disponível para Baixar"
SITUACAO_NENHUM_EVENTO = "Nenhum evento encontrado"
MAX_TENTATIVAS_DOWNLOAD = 3
MAX_PAGINAS_CONSULTA = 10

# Lê todas as linhas cadastradas no DataTables (inclusive páginas não visíveis) quando a API jQuery está ativa.
_JS_LER_TODAS_LINHAS_DATATABLES = """
() => {
    try {
        if (!window.jQuery || !window.jQuery.fn || !window.jQuery.fn.dataTable) return null;
        const tbl = window.jQuery('#DataTables_Table_0');
        if (!tbl.length || !window.jQuery.fn.dataTable.isDataTable(tbl)) return null;
        const dt = tbl.DataTable();
        const dados = dt.rows().data();
        if (!dados || typeof dados.length !== 'number') return null;

        const tmp = document.createElement('div');
        const limpar = (val) => {
            if (val === null || val === undefined) return '';
            tmp.innerHTML = String(val);
            return (tmp.textContent || tmp.innerText || '').replace(/\\s+/g, ' ').trim();
        };

        const resultado = [];
        for (let i = 0; i < dados.length; i++) {
            const row = dados[i];
            if (!row || row.length < 6) continue;
            tmp.innerHTML = String(row[6] || '');
            const link = tmp.querySelector('a.icone-baixar');
            resultado.push({
                numero: limpar(row[0]),
                solicitante: limpar(row[1]),
                tipo: limpar(row[2]),
                detalhamento: limpar(row[3]),
                situacao: limpar(row[4]),
                data_hora: limpar(row[5]),
                href_download: link ? (link.getAttribute('href') || '') : ''
            });
        }
        return {
            "origem": "datatables",
            "linhas": resultado,
        };
    } catch (e) {
        return null;
    }
}
"""
_JS_LER_LINHAS_VISIVEIS = """
() => {
    const linhas = document.querySelectorAll('#DataTables_Table_0 tbody tr');
    const resultado = [];
    for (const tr of linhas) {
        const style = window.getComputedStyle(tr);
        if (style.display === 'none' || style.visibility === 'hidden' || tr.offsetParent === null) {
            continue;
        }
        const tds = tr.querySelectorAll('td');
        if (tds.length < 7) continue;

        const link = tr.querySelector('a.icone-baixar');
        resultado.push({
            numero: (tds[0].innerText || '').trim(),
            solicitante: (tds[1].innerText || '').trim(),
            tipo: (tds[2].innerText || '').trim(),
            detalhamento: (tds[3].innerText || '').replace(/\\s+/g, ' ').trim(),
            situacao: (tds[4].innerText || '').trim(),
            data_hora: (tds[5].innerText || '').trim(),
            href_download: link ? (link.getAttribute('href') || '') : ''
        });
    }
    return resultado;
}
"""


def abrir_pagina_consulta(page: Page, timeout_ms: int = 20000) -> None:
    """Na Home (ou em qualquer página do portal com o menu superior), abre Download -> Consulta."""
    logger.info("[NAVEGACAO] Abrindo Download -> Consulta...")
    abrir_submenu_download(
        page=page,
        seletor_submenu=SEL_SUBMENU_CONSULTA,
        url_glob_esperada=URL_CONSULTA_REGEX,
        timeout_ms=timeout_ms,
    )


def executar_consulta_todas_solicitacoes(page: Page, timeout_ms: int = 20000) -> bool:
    """
    Seleciona 'Todas as Solicitações registradas' (value='1'), clica em 'Consultar'
    e aguarda a tabela de solicitações (ou aviso de ausência de registros) carregar.

    Retorna True se a tabela ficou visível; False se não houver registros retornados.
    """
    select_tipo = page.locator(SEL_TIPO_CONSULTA)
    select_tipo.wait_for(state="visible", timeout=timeout_ms)
    select_tipo.select_option(value="1")

    timeout_consulta_ms = max(timeout_ms, 45000)
    btn_consultar = page.locator(SEL_BTN_CONSULTAR)
    btn_consultar.wait_for(state="visible", timeout=timeout_ms)
    btn_consultar.click(no_wait_after=True, timeout=timeout_ms)

    timed_out_consulta = False
    try:
        page.wait_for_function(
            """
            (trechosErro) => {
                const tbl = document.querySelector('#DataTables_Table_0');
                if (tbl && tbl.offsetParent !== null) return true;
                const alertas = document.querySelectorAll('.alert-info, .alert-warning, .alert-danger, .validation-summary-errors');
                if (Array.from(alertas).some(el => el.offsetParent !== null && el.innerText.trim().length > 0)) {
                    return true;
                }
                const modais = document.querySelectorAll(
                    '.modal.in, .modal.show, .modal[style*="display: block"], [role="dialog"], .ui-dialog'
                );
                for (const m of modais) {
                    const st = window.getComputedStyle(m);
                    if (st.display !== 'none' && st.visibility !== 'hidden' && m.offsetParent !== null) {
                        const txt = (m.innerText || '').toLowerCase();
                        if (trechosErro.some(t => txt.includes(t)) || (txt.includes('oops') && txt.includes('ticket'))) {
                            return true;
                        }
                    }
                }
                const bodyTxt = document.body ? (document.body.innerText || '').toLowerCase() : '';
                return trechosErro.some(t => bodyTxt.includes(t));
            }
            """,
            arg=list(TRECHOS_MODAL_ERRO_PORTAL),
            timeout=timeout_consulta_ms,
        )
    except PlaywrightTimeoutError:
        timed_out_consulta = True

    try:
        page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    except PlaywrightTimeoutError:
        pass

    verificar_modal_erro_portal(page)

    erro = coletar_erro_visivel(page, (".alert-danger", ".validation-summary-errors"))
    if erro:
        raise RuntimeError(f"Erro ao consultar solicitações: {erro}")

    tabela = page.locator(SEL_TABELA_SOLICITACOES)
    if tabela.count() > 0 and tabela.is_visible():
        return True

    if timed_out_consulta:
        raise PortalInstabilidadeError(
            f"Tempo limite ({timeout_consulta_ms}ms) excedido ao aguardar resultado da consulta."
        )

    logger.info("[CONSULTA] Nenhuma tabela de solicitações exibida após consultar.")
    return False


def _obter_numero_pagina_atual(page: Page) -> str:
    """Lê o número da página ativa na barra de paginação do DataTables."""
    loc = page.locator(SEL_PAGINA_ATUAL).first
    if loc.count() > 0 and loc.is_visible():
        return loc.inner_text().strip()
    return "1"


def _avancar_proxima_pagina(page: Page, timeout_ms: int = 15000) -> bool:
    """Avança para a próxima página do DataTables usando clique e fallbacks JS/API."""
    btn_next = page.locator(SEL_BOTAO_PROXIMA_PAGINA)
    pagina_anterior = _obter_numero_pagina_atual(page)
    proxima_pagina_num = str(int(pagina_anterior) + 1) if pagina_anterior.isdigit() else ""

    tem_next_dom = btn_next.count() > 0 and btn_next.is_visible()
    if tem_next_dom:
        classes = (btn_next.get_attribute("class") or "").lower().split()
        if "disabled" in classes:
            return False
    else:
        # Fallback caso o botão 'next' não esteja visível, mas haja paginação via DataTables/numeração
        tem_proxima_dt = False
        try:
            tem_proxima_dt = bool(
                page.evaluate(
                    """
                    () => {
                        if (!window.jQuery || !window.jQuery.fn || !window.jQuery.fn.dataTable) return false;
                        const tbl = window.jQuery('#DataTables_Table_0');
                        if (!tbl.length || !window.jQuery.fn.dataTable.isDataTable(tbl)) return false;
                        const info = tbl.DataTable().page.info();
                        return info && (info.page + 1) < info.pages;
                    }
                    """
                )
            )
        except Exception:
            tem_proxima_dt = False
        if not tem_proxima_dt:
            verificar_modal_erro_portal(page)
            return False

    primeira_celula = page.locator(f"{SEL_TABELA_SOLICITACOES} tbody tr td").first
    texto_primeira_celula = primeira_celula.inner_text().strip() if primeira_celula.count() > 0 else ""

    def _aguardar_troca_pagina(espera_ms: int) -> bool:
        try:
            page.wait_for_function(
                """
                ([pagAnt, celAnt]) => {
                    const cur = document.querySelector('#DataTables_Table_0_paginate a.paginate_button.current');
                    if (cur && cur.innerText.trim() !== pagAnt) return true;
                    const td = document.querySelector('#DataTables_Table_0 tbody tr td');
                    return Boolean(td && td.innerText.trim() !== celAnt);
                }
                """,
                arg=[pagina_anterior, texto_primeira_celula],
                timeout=espera_ms,
            )
            return True
        except PlaywrightTimeoutError:
            return False

    # 1) Tentativa padrão: clique no botão 'Próxima' (#DataTables_Table_0_next)
    if tem_next_dom:
        try:
            btn_next.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        try:
            btn_next.click(timeout=min(timeout_ms, 5000))
        except Exception as exc:
            logger.debug(f"[DOWNLOAD] Clique normal em 'Próxima' falhou na pág. {pagina_anterior}: {exc}")

        if _aguardar_troca_pagina(min(timeout_ms, 6000)):
            verificar_modal_erro_portal(page)
            return True

    # 2) Fallback: clicar diretamente no botão numérico da próxima página (ex: '2')
    if proxima_pagina_num:
        try:
            btn_num = page.locator(
                f"#DataTables_Table_0_paginate a.paginate_button",
                has_text=re.compile(rf"^\s*{re.escape(proxima_pagina_num)}\s*$"),
            ).first
            if btn_num.count() > 0 and btn_num.is_visible():
                btn_num.click(timeout=min(timeout_ms, 5000))
                if _aguardar_troca_pagina(min(timeout_ms, 6000)):
                    verificar_modal_erro_portal(page)
                    return True
        except Exception as exc:
            logger.debug(f"[DOWNLOAD] Clique no botão da página {proxima_pagina_num} falhou: {exc}")

    # 3) Fallback via JS click no botão 'Próxima'
    if tem_next_dom:
        try:
            btn_next.evaluate("el => el.click()")
        except Exception:
            pass
        if _aguardar_troca_pagina(min(timeout_ms, 5000)):
            verificar_modal_erro_portal(page)
            return True

    # 4) Fallback via API DataTables (page('next').draw('page'))
    try:
        acionado = page.evaluate(
            """
            () => {
                if (!window.jQuery || !window.jQuery.fn || !window.jQuery.fn.dataTable) return false;
                const tbl = window.jQuery('#DataTables_Table_0');
                if (!tbl.length || !window.jQuery.fn.dataTable.isDataTable(tbl)) return false;
                const dt = tbl.DataTable();
                const info = dt.page.info();
                if (!info || (info.page + 1) >= info.pages) return false;
                dt.page('next').draw('page');
                return true;
            }
            """
        )
        if acionado and _aguardar_troca_pagina(min(timeout_ms, 6000)):
            verificar_modal_erro_portal(page)
            return True
    except Exception as exc:
        logger.debug(f"[DOWNLOAD] Fallback via API DataTables falhou: {exc}")

    verificar_modal_erro_portal(page)
    logger.warning(
        f"[DOWNLOAD] Não foi possível avançar da página {pagina_anterior} para a próxima página."
    )
    return False


def _sanitizar_nome_arquivo(nome_sugerido: str, numero_solicitacao: str) -> str:
    """Remove diretórios e caracteres inválidos no Windows do nome sugerido pelo portal."""
    apenas_nome = Path(str(nome_sugerido or "")).name
    limpo = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", apenas_nome).strip(" .")
    if not limpo:
        limpo = f"pedido_{numero_solicitacao}.zip"
    if numero_solicitacao and numero_solicitacao not in limpo:
        return f"{numero_solicitacao}_{limpo}"
    return limpo


def _localizar_link_download_linha(page: Page, numero_solicitacao: str) -> Any:
    """Localiza o link `a.icone-baixar` dentro da linha exata da tabela (sem interpolar href no CSS)."""
    padrao_num = re.compile(rf"^\s*{re.escape(numero_solicitacao)}\s*$")
    linha = page.locator(f"{SEL_TABELA_SOLICITACOES} tbody tr").filter(
        has=page.locator("td:first-child", has_text=padrao_num)
    ).first
    link_baixar = linha.locator("a.icone-baixar").first
    link_baixar.wait_for(state="visible", timeout=5000)
    return link_baixar


def _salvar_download_linha(
    page: Page,
    link_baixar: Any,
    numero_solicitacao: str,
    pasta_destino: Path,
    timeout_ms: int,
) -> Path:
    """Dispara o clique no ícone de download interceptando o arquivo via `expect_download()`."""
    pasta_destino.mkdir(parents=True, exist_ok=True)
    with page.expect_download(timeout=timeout_ms) as download_info:
        link_baixar.click()

    download = download_info.value
    nome_arquivo = _sanitizar_nome_arquivo(download.suggested_filename, numero_solicitacao)
    caminho_final = pasta_destino / nome_arquivo
    download.save_as(str(caminho_final))
    return caminho_final


def _baixar_com_retentativa(
    page: Page,
    numero_solicitacao: str,
    pasta_destino: Path,
    timeout_ms: int,
    max_tentativas: int = MAX_TENTATIVAS_DOWNLOAD,
) -> Path:
    """Tenta baixar o arquivo da solicitação até `max_tentativas` vezes antes de propagar erro."""
    ultimo_erro: Exception | None = None
    for tentativa in range(1, max_tentativas + 1):
        try:
            link_baixar = _localizar_link_download_linha(page, numero_solicitacao)
            return _salvar_download_linha(
                page=page,
                link_baixar=link_baixar,
                numero_solicitacao=numero_solicitacao,
                pasta_destino=pasta_destino,
                timeout_ms=timeout_ms,
            )
        except Exception as exc:
            verificar_modal_erro_portal(page)
            ultimo_erro = exc
            logger.warning(
                f"[DOWNLOAD] Tentativa {tentativa}/{max_tentativas} falhou para pedido "
                f"{numero_solicitacao}: {exc}"
            )
            if tentativa < max_tentativas:
                try:
                    page.wait_for_timeout(1000)
                except Exception:
                    pass
    assert ultimo_erro is not None
    raise ultimo_erro


def baixar_solicitacoes_disponiveis(
    page: Page,
    pasta_destino: Path | str = "downloads",
    baixar: bool = True,
    limite_downloads: int | None = None,
    timeout_ms: int = 60000,
) -> dict[str, Any]:
    """
    Percorre todas as páginas da tabela de solicitações e baixa (ou apenas lista, se
    `baixar=False`) todas as linhas cuja Situação seja 'Disponível para Baixar'.
    """
    destino = Path(pasta_destino)
    pedidos_vistos: set[str] = set()
    encontrados: list[dict[str, str]] = []
    arquivos_baixados: list[str] = []
    paginas_percorridas = 0
    limite_atingido = False

    while True:
        paginas_percorridas += 1
        pagina_atual = _obter_numero_pagina_atual(page)
        linhas_visiveis = page.evaluate(_JS_LER_LINHAS_VISIVEIS)
        logger.info(f"[DOWNLOAD] Página {pagina_atual}: {len(linhas_visiveis)} linhas visíveis.")

        for item in linhas_visiveis:
            numero = item["numero"]
            if not numero or numero in pedidos_vistos:
                continue
            pedidos_vistos.add(numero)

            if SITUACAO_DISPONIVEL.lower() not in item["situacao"].lower():
                continue

            href_download = item["href_download"]
            if not href_download:
                logger.warning(
                    f"[DOWNLOAD] Pedido {numero} está '{item['situacao']}', mas sem link de download."
                )
                continue

            encontrados.append({
                "numero": numero,
                "detalhamento": item["detalhamento"],
                "situacao": item["situacao"],
                "data_hora": item["data_hora"],
            })

            if baixar:
                caminho = _baixar_com_retentativa(
                    page=page,
                    numero_solicitacao=numero,
                    pasta_destino=destino,
                    timeout_ms=timeout_ms,
                )
                arquivos_baixados.append(str(caminho))
                logger.info(f"[DOWNLOAD] Pedido {numero} salvo em: {caminho}")

                if limite_downloads is not None and len(arquivos_baixados) >= limite_downloads:
                    limite_atingido = True
                    break
            else:
                logger.info(
                    f"[DOWNLOAD - SIMULACAO] Disponível: pedido={numero} | "
                    f"{item['detalhamento']} | {item['data_hora']}"
                )
                if limite_downloads is not None and len(encontrados) >= limite_downloads:
                    limite_atingido = True
                    break

        if limite_atingido or not _avancar_proxima_pagina(page):
            break

    return {
        "paginas_percorridas": paginas_percorridas,
        "total_disponiveis_encontrados": len(encontrados),
        "total_baixados": len(arquivos_baixados),
        "arquivos": arquivos_baixados,
        "itens_disponiveis": encontrados,
    }


def _linha_corresponde_item(linha_tabela: dict[str, str], item_lote: dict[str, Any]) -> bool:
    """Verifica se a linha da tabela de Consulta corresponde ao item registrado no lote."""
    num_lote = str(item_lote.get("numero_solicitacao") or "").strip()
    if num_lote:
        return linha_tabela["numero"] == num_lote

    dt_ini = str(item_lote.get("data_inicio") or "").strip()
    dt_fim = str(item_lote.get("data_fim") or "").strip()
    detalhamento = linha_tabela.get("detalhamento") or ""
    if not (dt_ini and dt_fim and dt_ini in detalhamento and dt_fim in detalhamento):
        return False

    h_ini = str(item_lote.get("hora_inicio") or "").strip()
    h_fim = str(item_lote.get("hora_fim") or "").strip()
    if h_ini and h_fim and re.search(r"\d{2}:\d{2}", detalhamento):
        if not (h_ini in detalhamento and h_fim in detalhamento):
            return False

    dt_sol_ini = str(item_lote.get("data_solicitacao") or "").strip()
    dt_sol_fim = str(item_lote.get("data_solicitacao_fim") or "").strip()
    if dt_sol_ini or dt_sol_fim:
        data_hora_portal = str(linha_tabela.get("data_hora") or "")
        m_dt = re.search(r"(\d{2}/\d{2}/\d{4})", data_hora_portal)
        if not m_dt:
            return False
        try:
            d_portal = datetime.strptime(m_dt.group(1), "%d/%m/%Y").date()
            if dt_sol_ini and d_portal < datetime.strptime(dt_sol_ini, "%d/%m/%Y").date():
                return False
            if dt_sol_fim and d_portal > datetime.strptime(dt_sol_fim, "%d/%m/%Y").date():
                return False
        except ValueError:
            return False

    return True


def consultar_e_baixar_itens_lote(
    page: Page,
    itens_lote: list[dict[str, Any]],
    pasta_empresa: Path | str,
    timeout_ms: int = 60000,
    lote_com_7_dias: bool = False,
    forcar_redownload: bool = False,
    on_item_atualizado: Callable[[dict[str, Any]], None] | None = None,
    progresso_pagina_cb: Callable[[str, int, int], None] | None = None,
    max_paginas: int = MAX_PAGINAS_CONSULTA,
) -> list[dict[str, Any]]:
    """
    Para um CNPJ já ativo na página de Consulta (após `executar_consulta_todas_solicitacoes`),
    localiza cada item pendente do lote na tabela, baixa os que estiverem 'Disponível para Baixar'
    na `pasta_empresa` (com até 3 tentativas e persistência imediata via `on_item_atualizado`)
    e retorna a lista com o status atualizado de cada item.
    """
    destino = Path(pasta_empresa)
    resultados: list[dict[str, Any]] = []
    pendentes: dict[int, dict[str, Any]] = {}

    def _registrar_resultado(res: dict[str, Any]) -> None:
        resultados.append(res)
        if on_item_atualizado:
            on_item_atualizado(res)

    for item in itens_lote:
        arq_existente = str(item.get("arquivo_baixado") or "").strip()
        respeitar_existente = (not forcar_redownload) or bool(item.get("_baixado_nesta_execucao"))
        ja_baixado = (
            respeitar_existente
            and (item.get("status") == "Baixado" or bool(arq_existente))
            and arq_existente
            and Path(arq_existente).exists()
        )
        if ja_baixado:
            status_preservado = (
                item.get("status")
                if item.get("status") not in ("", "Baixado")
                else SITUACAO_DISPONIVEL
            )
            _registrar_resultado({
                "item_id": item["id"],
                "numero_solicitacao": item.get("numero_solicitacao") or "",
                "status": status_preservado,
                "detalhe_status": "Arquivo já baixado anteriormente.",
                "arquivo_baixado": arq_existente,
                "baixado_agora": False,
            })
        else:
            pendentes[int(item["id"])] = item

    if not pendentes:
        return resultados

    numeros_atribuidos: set[str] = {
        str(it.get("numero_solicitacao") or "").strip()
        for it in itens_lote
        if str(it.get("numero_solicitacao") or "").strip() and int(it["id"]) not in pendentes
    }
    paginas_percorridas = 0

    while pendentes:
        paginas_percorridas += 1
        pagina_atual = _obter_numero_pagina_atual(page)
        linhas_visiveis = page.evaluate(_JS_LER_LINHAS_VISIVEIS)
        logger.info(
            f"[DOWNLOAD] Página {pagina_atual}: {len(linhas_visiveis)} linha(s) visível(is), "
            f"{len(pendentes)} item(ns) pendente(s)."
        )
        if progresso_pagina_cb:
            progresso_pagina_cb(str(pagina_atual), len(linhas_visiveis), len(pendentes))

        for row in linhas_visiveis:
            num_row = row["numero"]
            if not num_row or num_row in numeros_atribuidos:
                continue

            item_id_match = None
            for item_id, item_lote in pendentes.items():
                if _linha_corresponde_item(row, item_lote):
                    item_id_match = item_id
                    break

            if item_id_match is None:
                continue

            numeros_atribuidos.add(num_row)
            pendentes.pop(item_id_match)
            situacao = row["situacao"] or "Desconhecido"

            if SITUACAO_DISPONIVEL.lower() in situacao.lower() and row["href_download"]:
                try:
                    caminho = _baixar_com_retentativa(
                        page=page,
                        numero_solicitacao=num_row,
                        pasta_destino=destino,
                        timeout_ms=timeout_ms,
                    )
                    _registrar_resultado({
                        "item_id": item_id_match,
                        "numero_solicitacao": num_row,
                        "status": SITUACAO_DISPONIVEL,
                        "detalhe_status": f"Baixado em {destino.name}",
                        "arquivo_baixado": str(caminho),
                        "baixado_agora": True,
                    })
                except (PortalInstabilidadeError, GovBrIndisponivelError):
                    raise
                except Exception as exc:
                    verificar_modal_erro_portal(page)
                    _registrar_resultado({
                        "item_id": item_id_match,
                        "numero_solicitacao": num_row,
                        "status": "Erro ao baixar",
                        "detalhe_status": (
                            f"Falha ao baixar após {MAX_TENTATIVAS_DOWNLOAD} tentativas: {exc}"
                        ),
                        "arquivo_baixado": "",
                    })
            else:
                sit_lower = situacao.lower()
                if SITUACAO_NENHUM_EVENTO.lower() in sit_lower:
                    status_item = SITUACAO_NENHUM_EVENTO
                    detalhe = "Nenhum evento encontrado no período consultado."
                elif "finalizado" in sit_lower and not row.get("href_download"):
                    status_item = "Indisponível"
                    detalhe = "Prazo de 7 dias expirado no portal (Finalizado)."
                elif lote_com_7_dias and any(
                    k in sit_lower for k in ("indispon", "expirad", "exclu")
                ):
                    status_item = "Indisponível"
                    detalhe = f"Indisponível para download no portal (7 dias) - {situacao}."
                elif "solicitado" in sit_lower or "processamento" in sit_lower:
                    status_item = situacao
                    detalhe = "Ainda não disponibilizado pelo eSocial."
                else:
                    status_item = situacao
                    detalhe = f"Situação no portal: {situacao}."
                _registrar_resultado({
                    "item_id": item_id_match,
                    "numero_solicitacao": num_row,
                    "status": status_item,
                    "detalhe_status": detalhe,
                    "arquivo_baixado": "",
                })

            if not pendentes:
                break

        if not pendentes:
            break

        if max_paginas > 0 and paginas_percorridas >= max_paginas:
            logger.info(
                f"[DOWNLOAD] Limite de {max_paginas} página(s) atingido na Consulta com "
                f"{len(pendentes)} item(ns) pendente(s)."
            )
            break

        if not _avancar_proxima_pagina(page):
            break

    if pendentes:
        verificar_modal_erro_portal(page)

    for item_id, item_lote in pendentes.items():
        if lote_com_7_dias:
            status_nao_loc = "Indisponível"
            detalhe_nao_loc = "Indisponível para download no portal após 7 dias (não localizado)."
        else:
            status_nao_loc = "Não localizado"
            detalhe_nao_loc = "Solicitação não encontrada na tabela de Consulta."
        _registrar_resultado({
            "item_id": item_id,
            "numero_solicitacao": str(item_lote.get("numero_solicitacao") or ""),
            "status": status_nao_loc,
            "detalhe_status": detalhe_nao_loc,
            "arquivo_baixado": "",
        })

    logger.info(
        f"[DOWNLOAD] Consulta de lote finalizada ({paginas_percorridas} página(s), {len(resultados)} item(ns))."
    )
    return resultados
