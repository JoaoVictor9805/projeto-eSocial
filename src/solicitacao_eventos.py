import logging
import re
from datetime import datetime
from typing import Any

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError

from src.perfil_esocial import abrir_submenu_download, coletar_erro_visivel

logger = logging.getLogger("RoboESocial")

MINUTOS_PERMITIDOS = ("00", "10", "20", "30", "40", "50")

# Seletores específicos da tela de Solicitação de Eventos
SEL_SUBMENU_SOLICITACAO = 'a[href="/portal/download/Pedido/Solicitacao"]'
SEL_TIPO_PEDIDO = "#TipoPedido"
VALOR_TODOS_EVENTOS_PERIODO = "1"
SEL_DATA_INICIAL = "#DataInicial"
SEL_HORA_INICIAL = "#HoraInicial"
SEL_MINUTO_INICIAL = "#MinutoInicial"
SEL_DATA_FINAL = "#DataFinal"
SEL_HORA_FINAL = "#HoraFinal"
SEL_MINUTO_FINAL = "#MinutoFinal"
SEL_BTN_SALVAR = "#btnSalvar"


def _validar_data_br(data_str: str) -> str:
    """Valida e normaliza uma data no formato DD/MM/AAAA."""
    texto = str(data_str or "").strip()
    try:
        dt = datetime.strptime(texto, "%d/%m/%Y")
    except ValueError as exc:
        raise ValueError(f"Data inválida: '{data_str}'. Use o formato DD/MM/AAAA.") from exc
    return dt.strftime("%d/%m/%Y")


def _separar_hora_minuto(horario_str: str) -> tuple[str, str]:
    """Valida horário HH:MM respeitando a regra do eSocial de minutos múltiplos de 10."""
    texto = str(horario_str or "").strip()
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", texto)
    if not match:
        raise ValueError(f"Horário inválido: '{horario_str}'. Use o formato HH:MM (ex.: 00:00, 23:50).")

    hora_int = int(match.group(1))
    minuto = match.group(2)
    if not 0 <= hora_int <= 23:
        raise ValueError(f"Hora inválida em '{horario_str}': deve estar entre 00 e 23.")
    if minuto not in MINUTOS_PERMITIDOS:
        raise ValueError(
            f"Minuto inválido em '{horario_str}': o eSocial aceita apenas {MINUTOS_PERMITIDOS}."
        )
    return f"{hora_int:02d}", minuto


def abrir_pagina_solicitacao(page: Page, timeout_ms: int = 20000) -> None:
    """Na Home do portal, abre o menu 'Download' e acessa 'Solicitação'."""
    logger.info("[NAVEGACAO] Abrindo Download -> Solicitação...")
    abrir_submenu_download(
        page=page,
        seletor_submenu=SEL_SUBMENU_SOLICITACAO,
        url_glob_esperada="**/download/Pedido/Solicitacao**",
        timeout_ms=timeout_ms,
    )


def _capturar_numero_pedido_recem_criado(
    page: Page,
    dt_ini: str,
    dt_fim: str,
    timeout_ms: int = 10000,
) -> str:
    """
    Após o redirecionamento para Consulta, dispara a consulta rápida e tenta capturar
    o Número da Solicitação da linha mais recente compatível com o período enviado.
    """
    try:
        btn_consultar = page.locator('input[type="submit"][value="Consultar"]')
        if btn_consultar.count() == 0 or not btn_consultar.is_visible():
            return ""
        btn_consultar.click()

        page.wait_for_function(
            "() => { const t = document.querySelector('#DataTables_Table_0 tbody tr td'); return Boolean(t && t.offsetParent !== null); }",
            timeout=timeout_ms,
        )

        numero = page.evaluate(
            """
            ([dtIni, dtFim]) => {
                const linhas = document.querySelectorAll('#DataTables_Table_0 tbody tr');
                for (const tr of linhas) {
                    const tds = tr.querySelectorAll('td');
                    if (tds.length < 5) continue;
                    const det = (tds[3].innerText || '');
                    if (det.includes(dtIni) && det.includes(dtFim)) {
                        return (tds[0].innerText || '').trim();
                    }
                }
                return '';
            }
            """,
            [dt_ini, dt_fim],
        )
        return str(numero or "").strip()
    except Exception:
        return ""


def solicitar_todos_eventos_periodo(
    page: Page,
    data_inicio: str,
    data_fim: str,
    hora_inicio: str | None = None,
    hora_fim: str | None = None,
    salvar: bool = True,
    capturar_numero_pedido: bool = True,
    timeout_ms: int = 20000,
) -> dict[str, Any]:
    """
    Preenche a tela 'Cadastrar Solicitação' para 'Todos os eventos entregues em um
    determinado período' e clica em Salvar (quando `salvar=True`).

    Observação do portal eSocial: os seletores de hora/minuto só são exibidos quando
    `data_inicio == data_fim` (mesmo dia). Em intervalos de dias diferentes, os campos
    de horário não existem na tela.
    """
    dt_ini = _validar_data_br(data_inicio)
    dt_fim = _validar_data_br(data_fim)
    mesmo_dia = dt_ini == dt_fim

    h_ini = m_ini = h_fim = m_fim = None
    if mesmo_dia:
        h_ini, m_ini = _separar_hora_minuto(hora_inicio or "00:00")
        h_fim, m_fim = _separar_hora_minuto(hora_fim or "23:50")
    elif hora_inicio or hora_fim:
        logger.info(
            "[SOLICITACAO] Período com datas diferentes: o eSocial não exibe campos de horário; "
            "hora_inicio/hora_fim serão ignorados."
        )

    select_tipo = page.locator(SEL_TIPO_PEDIDO)
    select_tipo.wait_for(state="visible", timeout=timeout_ms)
    select_tipo.select_option(value=VALOR_TODOS_EVENTOS_PERIODO)

    # Preenche primeiro ambas as datas para o JS do portal decidir se exibe os campos de horário
    campo_dt_ini = page.locator(SEL_DATA_INICIAL)
    campo_dt_ini.wait_for(state="visible", timeout=timeout_ms)
    campo_dt_ini.fill(dt_ini)
    # Tab dispara change/blur e fecha o calendário flutuante (hasDatepicker)
    campo_dt_ini.press("Tab")

    campo_dt_fim = page.locator(SEL_DATA_FINAL)
    campo_dt_fim.wait_for(state="visible", timeout=timeout_ms)
    campo_dt_fim.fill(dt_fim)
    campo_dt_fim.press("Tab")

    if mesmo_dia:
        select_h_ini = page.locator(SEL_HORA_INICIAL)
        select_h_ini.wait_for(state="visible", timeout=5000)
        select_h_ini.select_option(value=h_ini)
        page.locator(SEL_MINUTO_INICIAL).select_option(value=m_ini)
        page.locator(SEL_HORA_FINAL).select_option(value=h_fim)
        page.locator(SEL_MINUTO_FINAL).select_option(value=m_fim)
        logger.info(
            f"[SOLICITACAO] Formulário preenchido (mesmo dia): {dt_ini} {h_ini}:{m_ini} até {dt_fim} {h_fim}:{m_fim}"
        )
    else:
        logger.info(f"[SOLICITACAO] Formulário preenchido (multi-dias): {dt_ini} até {dt_fim}")

    if not salvar:
        return {
            "salvo": False,
            "url_final": page.url,
            "mensagem": "Preenchido sem clicar em Salvar (modo simulação).",
        }

    btn_salvar = page.locator(SEL_BTN_SALVAR)
    btn_salvar.wait_for(state="visible", timeout=timeout_ms)
    btn_salvar.click()

    # Aguarda o redirecionamento para Consulta ou a exibição imediata de erro de validação na tela
    try:
        page.wait_for_function(
            """
            () => {
                if (window.location.href.toLowerCase().includes('/download/pedido/consulta')) return true;
                const erros = document.querySelectorAll('.validation-summary-errors, .alert-danger, .field-validation-error');
                return Array.from(erros).some(el => el.offsetParent !== null && el.innerText.trim().length > 0);
            }
            """,
            timeout=timeout_ms,
        )
    except PlaywrightTimeoutError:
        pass

    page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)

    erro_form = coletar_erro_visivel(
        page,
        (".validation-summary-errors", ".alert-danger", ".field-validation-error"),
    )
    if erro_form:
        raise RuntimeError(f"Erro retornado ao salvar solicitação: {erro_form}")

    texto_pos_envio = page.locator("body").inner_text()
    sucesso_detectado = (
        "/download/pedido/consulta" in (page.url or "").lower()
        or "solicitação enviada com sucesso" in texto_pos_envio.lower()
    )
    if not sucesso_detectado:
        raise RuntimeError(f"Não foi possível confirmar o envio da solicitação. URL atual: {page.url}")

    msg_sucesso = (
        "Solicitação enviada com sucesso."
        if "solicitação enviada com sucesso" in texto_pos_envio.lower()
        else "Solicitação enviada (redirecionado para Consulta)."
    )
    numero_solicitacao = ""
    if capturar_numero_pedido:
        numero_solicitacao = _capturar_numero_pedido_recem_criado(
            page=page,
            dt_ini=dt_ini,
            dt_fim=dt_fim,
        )

    return {
        "salvo": True,
        "url_final": page.url,
        "mensagem": msg_sucesso,
        "numero_solicitacao": numero_solicitacao,
    }
