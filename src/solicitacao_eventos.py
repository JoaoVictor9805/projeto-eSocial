import logging
import re
from datetime import date, datetime
from typing import Any

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError

from src.download_eventos import (
    _JS_LER_LINHAS_VISIVEIS,
    _JS_LER_TODAS_LINHAS_DATATABLES,
    _avancar_proxima_pagina,
    _linha_corresponde_item,
    abrir_pagina_consulta,
    executar_consulta_todas_solicitacoes,
)
from src.perfil_esocial import (
    PortalInstabilidadeError,
    TRECHOS_MODAL_ERRO_PORTAL,
    abrir_submenu_download,
    coletar_erro_visivel,
    verificar_modal_erro_portal,
)

logger = logging.getLogger("RoboESocial")

MINUTOS_PERMITIDOS = ("00", "10", "20", "30", "40", "50")

# Seletores específicos da tela de Solicitação de Eventos
SEL_SUBMENU_SOLICITACAO = 'a[href="/portal/download/Pedido/Solicitacao"]'
URL_SOLICITACAO_REGEX = re.compile(r".*/portal/download/pedido/solicitacao.*", re.IGNORECASE)
SEL_BTN_NOVA_SOLICITACAO = "a.btn-cadastro-tabela"
SEL_TIPO_PEDIDO = "#TipoPedido"
VALOR_TODOS_EVENTOS_PERIODO = "1"
SEL_DATA_INICIAL = "#DataInicial"
SEL_HORA_INICIAL = "#HoraInicial"
SEL_MINUTO_INICIAL = "#MinutoInicial"
SEL_DATA_FINAL = "#DataFinal"
SEL_HORA_FINAL = "#HoraFinal"
SEL_MINUTO_FINAL = "#MinutoFinal"
SEL_BTN_SALVAR = "#btnSalvar"

_REGEX_DATA_LIMITE = re.compile(
    r"(?:at[ée]\s+a\s+)?data\s+limite\s+de\s+(\d{2}/\d{2}/\d{4})",
    re.IGNORECASE,
)


class DataLimitePortalError(RuntimeError):
    """Levantada quando o período solicitado excede a data limite exibida pelo portal eSocial."""

    def __init__(self, data_limite: str, mensagem: str):
        super().__init__(mensagem)
        self.data_limite = data_limite


class PedidoExistenteNaoLocalizadoError(RuntimeError):
    """Levantada quando o portal informa pedido já existente, mas ele não é encontrado na Consulta."""


def _extrair_data_limite_texto(texto: str) -> date | None:
    """Extrai a data DD/MM/AAAA da mensagem 'As solicitações podem ser realizadas até a data limite de ...'."""
    if not texto:
        return None
    m = _REGEX_DATA_LIMITE.search(" ".join(texto.split()))
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%d/%m/%Y").date()
    except ValueError:
        return None


def obter_data_limite_portal(page: Page) -> date | None:
    """Lê a data limite atual exibida na página de Solicitação do eSocial."""
    try:
        texto = page.evaluate("() => document.body ? document.body.innerText : ''") or ""
    except Exception:
        return None
    return _extrair_data_limite_texto(texto)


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
        url_glob_esperada=URL_SOLICITACAO_REGEX,
        timeout_ms=timeout_ms,
    )


def abrir_nova_solicitacao_da_consulta(page: Page, timeout_ms: int = 20000) -> None:
    """
    Reutiliza o atalho 'Nova Solicitação' da tela de Consulta para cadastrar outro período
    do mesmo CNPJ sem voltar à Home nem refazer a troca de perfil.
    """
    if "/download/pedido/solicitacao" in (page.url or "").lower():
        return

    btn_nova = page.locator(SEL_BTN_NOVA_SOLICITACAO).first
    if btn_nova.count() > 0 and btn_nova.is_visible():
        logger.info("[NAVEGACAO] Clicando no atalho 'Nova Solicitação' na tela de Consulta...")
        btn_nova.click()
        try:
            page.wait_for_url(
                URL_SOLICITACAO_REGEX,
                wait_until="domcontentloaded",
                timeout=min(timeout_ms, 5000),
            )
        except PlaywrightTimeoutError:
            if "/download/pedido/solicitacao" not in (page.url or "").lower():
                verificar_modal_erro_portal(page)
                raise
        try:
            page.wait_for_load_state("domcontentloaded", timeout=min(timeout_ms, 5000))
        except PlaywrightTimeoutError:
            pass
        verificar_modal_erro_portal(page)
        page.locator(SEL_TIPO_PEDIDO).wait_for(state="visible", timeout=timeout_ms)
        return

    abrir_pagina_solicitacao(page, timeout_ms=timeout_ms)


def _chave_numerica_pedido(numero: str) -> int:
    digitos = re.sub(r"\D", "", str(numero or ""))
    return int(digitos) if digitos else 0


def _localizar_pedido_existente_consulta(
    page: Page,
    dt_ini: str,
    dt_fim: str,
    hora_ini: str | None = None,
    hora_fim: str | None = None,
    numeros_ja_conhecidos: set[str] | None = None,
    timeout_ms: int = 20000,
) -> dict[str, str] | None:
    """
    Quando o portal recusa o envio informando 'Já existe um pedido do mesmo tipo',
    acessa Download -> Consulta, executa a consulta e localiza o pedido correspondente
    ao mesmo período/horário, retornando `numero_solicitacao` e `situacao`.
    """
    if "/download/pedido/consulta" not in (page.url or "").lower():
        abrir_pagina_consulta(page, timeout_ms=timeout_ms)

    if not executar_consulta_todas_solicitacoes(page, timeout_ms=timeout_ms):
        return None

    item_ref = {
        "data_inicio": dt_ini,
        "data_fim": dt_fim,
        "hora_inicio": hora_ini or "",
        "hora_fim": hora_fim or "",
    }
    conhecidos = set(numeros_ja_conhecidos or set())
    candidatos_novos: list[dict[str, str]] = []
    candidatos_todos: list[dict[str, str]] = []

    paginas_percorridas = 0
    total_linhas_lidas = 0
    usando_datatables_completo = False
    max_paginas = 50

    while paginas_percorridas < max_paginas:
        paginas_percorridas += 1
        if paginas_percorridas == 1:
            bruto = page.evaluate(_JS_LER_TODAS_LINHAS_DATATABLES)
            if isinstance(bruto, dict) and bruto.get("origem") == "datatables":
                linhas = bruto.get("linhas") or []
                usando_datatables_completo = True
            elif isinstance(bruto, list):
                linhas = bruto
            else:
                linhas = page.evaluate(_JS_LER_LINHAS_VISIVEIS) or []
        else:
            linhas = page.evaluate(_JS_LER_LINHAS_VISIVEIS) or []

        total_linhas_lidas += len(linhas)
        for row in linhas:
            tipo = str(row.get("tipo") or "").lower()
            if tipo and not any(t in tipo for t in ("todos os eventos", "período", "periodo")):
                continue
            if not _linha_corresponde_item(row, item_ref):
                continue
            num = str(row.get("numero") or "").strip()
            if not num:
                continue
            registro = {
                "numero_solicitacao": num,
                "situacao": str(row.get("situacao") or "").strip(),
            }
            candidatos_todos.append(registro)
            if num not in conhecidos:
                candidatos_novos.append(registro)

        if usando_datatables_completo or not _avancar_proxima_pagina(page):
            break

    lista_alvo = candidatos_novos or candidatos_todos
    if not lista_alvo:
        logger.warning(
            f"[SOLICITACAO] Pedido existente ({dt_ini} a {dt_fim}) não encontrado na Consulta "
            f"após inspecionar {total_linhas_lidas} linha(s) em {paginas_percorridas} página(s)."
        )
        return None

    lista_alvo.sort(key=lambda r: _chave_numerica_pedido(r["numero_solicitacao"]), reverse=True)
    return lista_alvo[0]


def _capturar_numero_pedido_recem_criado(
    page: Page,
    dt_ini: str,
    dt_fim: str,
    hora_ini: str | None = None,
    hora_fim: str | None = None,
    numeros_ja_conhecidos: set[str] | None = None,
    timeout_ms: int = 10000,
) -> str:
    """
    Após o redirecionamento para Consulta, dispara a consulta rápida e tenta capturar
    o Número da Solicitação mais recente compatível com o período enviado (ignorando
    números já registrados anteriormente no lote).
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

        conhecidos = sorted(numeros_ja_conhecidos or set())
        numero = page.evaluate(
            """
            ([dtIni, dtFim, hIni, hFim, conhecidos]) => {
                const conhecidosSet = new Set(conhecidos || []);
                const linhas = document.querySelectorAll('#DataTables_Table_0 tbody tr');
                const candidatos = [];
                for (const tr of linhas) {
                    const tds = tr.querySelectorAll('td');
                    if (tds.length < 5) continue;
                    const num = (tds[0].innerText || '').trim();
                    if (!num || conhecidosSet.has(num)) continue;
                    const det = (tds[3].innerText || '').replace(/\\s+/g, ' ').trim();
                    if (det.includes(dtIni) && det.includes(dtFim)) {
                        const bateHora = Boolean(hIni && hFim && det.includes(hIni) && det.includes(hFim));
                        candidatos.push({ num, bateHora });
                    }
                }
                if (candidatos.length === 0) return '';
                const comHora = candidatos.filter(c => c.bateHora);
                const lista = comHora.length > 0 ? comHora : candidatos;
                lista.sort((a, b) => {
                    const na = parseInt(a.num.replace(/\\D/g, ''), 10) || 0;
                    const nb = parseInt(b.num.replace(/\\D/g, ''), 10) || 0;
                    return nb - na;
                });
                return lista[0].num;
            }
            """,
            [dt_ini, dt_fim, hora_ini or "", hora_fim or "", conhecidos],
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
    numeros_ja_conhecidos: set[str] | None = None,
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
    d_ini = datetime.strptime(dt_ini, "%d/%m/%Y").date()
    d_fim = datetime.strptime(dt_fim, "%d/%m/%Y").date()
    mesmo_dia = dt_ini == dt_fim

    data_limite = obter_data_limite_portal(page)
    data_limite_str = data_limite.strftime("%d/%m/%Y") if data_limite else ""
    if data_limite is not None and (d_ini > data_limite or d_fim > data_limite):
        raise DataLimitePortalError(
            data_limite_str,
            f"Data informada ({dt_ini} a {dt_fim}) excede a data limite do portal ({data_limite_str}).",
        )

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
            "data_limite": data_limite_str,
        }

    timeout_envio_ms = max(timeout_ms, 45000)
    btn_salvar = page.locator(SEL_BTN_SALVAR)
    btn_salvar.wait_for(state="visible", timeout=timeout_ms)
    btn_salvar.click(no_wait_after=True, timeout=timeout_ms)

    # Aguarda redirecionamento para Consulta, erro de validação ou modal/página de erro interno
    timed_out_envio = False
    try:
        page.wait_for_function(
            """
            (trechosErro) => {
                if (window.location.href.toLowerCase().includes('/download/pedido/consulta')) return true;
                const erros = document.querySelectorAll('.validation-summary-errors, .alert-danger, .field-validation-error');
                if (Array.from(erros).some(el => el.offsetParent !== null && el.innerText.trim().length > 0)) {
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
            timeout=timeout_envio_ms,
        )
    except PlaywrightTimeoutError:
        timed_out_envio = True

    try:
        page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    except PlaywrightTimeoutError:
        pass

    verificar_modal_erro_portal(page)

    erro_form = coletar_erro_visivel(
        page,
        (".validation-summary-errors", ".alert-danger", ".field-validation-error"),
    )
    if erro_form:
        erro_norm = " ".join(erro_form.lower().split())
        if "já existe um pedido do mesmo tipo" in erro_norm or "ja existe um pedido do mesmo tipo" in erro_norm:
            logger.warning(
                f"[SOLICITACAO] Portal informou pedido já existente ({erro_form}). Localizando na Consulta..."
            )
            existente = _localizar_pedido_existente_consulta(
                page=page,
                dt_ini=dt_ini,
                dt_fim=dt_fim,
                hora_ini=f"{h_ini}:{m_ini}" if mesmo_dia else None,
                hora_fim=f"{h_fim}:{m_fim}" if mesmo_dia else None,
                numeros_ja_conhecidos=numeros_ja_conhecidos,
                timeout_ms=timeout_ms,
            )
            if existente is None:
                raise PedidoExistenteNaoLocalizadoError(
                    f"Solicitação não encontrada na tela de Consulta para o período {dt_ini} a {dt_fim} "
                    "(portal informou que já existe um pedido do mesmo tipo)."
                )
            return {
                "salvo": True,
                "pedido_existente": True,
                "url_final": page.url,
                "mensagem": "Pedido já existente localizado na consulta.",
                "numero_solicitacao": existente["numero_solicitacao"],
                "situacao_portal": existente["situacao"] or "Solicitado",
                "data_limite": data_limite_str,
            }

        dt_erro = _extrair_data_limite_texto(erro_form) or data_limite
        dt_erro_str = dt_erro.strftime("%d/%m/%Y") if dt_erro else data_limite_str
        if any(
            termo in erro_norm
            for termo in ("data limite", "data inválida", "data invalida", "não pode ser superior", "maior que")
        ) or (dt_erro is not None and (d_ini > dt_erro or d_fim > dt_erro)):
            raise DataLimitePortalError(dt_erro_str, erro_form)
        raise RuntimeError(f"Erro retornado ao salvar solicitação: {erro_form}")

    texto_pos_envio = page.locator("body").inner_text()
    sucesso_detectado = (
        "/download/pedido/consulta" in (page.url or "").lower()
        or "solicitação enviada com sucesso" in texto_pos_envio.lower()
    )
    if not sucesso_detectado:
        if timed_out_envio:
            raise PortalInstabilidadeError(
                f"Tempo limite ({timeout_envio_ms}ms) excedido ao aguardar resposta após salvar solicitação."
            )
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
            hora_ini=f"{h_ini}:{m_ini}" if mesmo_dia else None,
            hora_fim=f"{h_fim}:{m_fim}" if mesmo_dia else None,
            numeros_ja_conhecidos=numeros_ja_conhecidos,
        )

    return {
        "salvo": True,
        "url_final": page.url,
        "mensagem": msg_sucesso,
        "numero_solicitacao": numero_solicitacao,
        "data_limite": data_limite_str,
    }
