import logging
import re
from typing import Callable
from urllib.parse import urljoin

from playwright.sync_api import BrowserContext, Page, TimeoutError as PlaywrightTimeoutError

logger = logging.getLogger("RoboESocial")

# Seletores compartilhados de navegação e troca de perfil no portal eSocial
SEL_TROCAR_PERFIL = "a.alterar-perfil"
SEL_PERFIL_ACESSO = "#perfilAcesso"
OPCAO_PROCURADOR_PJ = "Procurador de Pessoa Jurídica - CNPJ"
SEL_CAMPO_CNPJ = "#procuradorCnpj"
SEL_BTN_VERIFICAR_CNPJ = "#btn-verificar-procuracao-cnpj"
SEL_MODULO_GERAL = "#geral"
SEL_MENU_DOWNLOAD = "#menuDownload"
SEL_LINK_SAIR = "#sairAplicacao"
TRECHOS_GOVBR_INDISPONIVEL = (
    "sistema gov.br está indisponível",
    "gov.br está indisponível",
)


class GovBrIndisponivelError(RuntimeError):
    """Levantada quando o portal exibe indisponibilidade temporária do GOV.BR."""


def verificar_govbr_indisponivel(page: Page) -> None:
    """Verifica se a página atual exibe a mensagem de indisponibilidade do GOV.BR."""
    if page is None or page.is_closed():
        return
    try:
        texto = page.evaluate("() => document.body ? document.body.innerText : ''") or ""
    except Exception:
        return
    texto_norm = " ".join(texto.lower().split())
    if any(trecho in texto_norm for trecho in TRECHOS_GOVBR_INDISPONIVEL):
        raise GovBrIndisponivelError(
            "Prezado usuário, no momento o sistema GOV.BR está indisponível."
        )


def normalizar_cnpj(cnpj: str) -> tuple[str, str]:
    """Valida e devolve o CNPJ em dois formatos: apenas dígitos e mascarado (XX.XXX.XXX/XXXX-XX)."""
    digitos = re.sub(r"\D", "", str(cnpj or ""))
    if len(digitos) != 14:
        raise ValueError(f"CNPJ inválido: '{cnpj}'. Informe exatamente 14 dígitos.")
    formatado = f"{digitos[:2]}.{digitos[2:5]}.{digitos[5:8]}/{digitos[8:12]}-{digitos[12:]}"
    return digitos, formatado


def coletar_erro_visivel(page: Page, seletores: tuple[str, ...]) -> str:
    """Retorna o texto do primeiro elemento de alerta/erro visível na tela, caso exista."""
    for sel in seletores:
        loc = page.locator(sel).first
        try:
            if loc.count() > 0 and loc.is_visible():
                txt = loc.inner_text().strip()
                if txt:
                    return txt
        except Exception:
            continue
    return ""


def garantir_pagina_esocial(
    context: BrowserContext,
    page: Page | None = None,
    timeout_ms: int = 30000,
) -> Page:
    """Localiza a aba autenticada do portal eSocial, traz para frente e aguarda o carregamento."""
    aba_alvo = None
    for aba in context.pages:
        if "esocial.gov.br" in (aba.url or "").lower():
            aba_alvo = aba
            break

    if aba_alvo is None:
        if page is not None:
            aba_alvo = page
        elif context.pages:
            aba_alvo = context.pages[-1]
        else:
            raise RuntimeError("Nenhuma aba aberta encontrada no navegador.")

    aba_alvo.bring_to_front()
    if "/portal/" not in (aba_alvo.url or "").lower():
        aba_alvo.wait_for_url("**/portal/**", timeout=timeout_ms)
    aba_alvo.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    return aba_alvo


def gerar_nome_pasta_empresa(razao_social: str, cnpj: str, max_nome: int = 45) -> str:
    """
    Gera nome de pasta seguro para o Windows no padrão `<NOME_ATE_45_CHARS> - <CNPJ_DIGITOS>`,
    evitando colisões entre filiais e estouro do limite de caminho.
    """
    cnpj_digitos, _ = normalizar_cnpj(cnpj)
    nome_limpo = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", str(razao_social or ""))
    nome_limpo = re.sub(r"\s+", " ", nome_limpo).strip().rstrip(" .")
    if not nome_limpo:
        return cnpj_digitos

    nome_curto = nome_limpo[:max_nome].rstrip(" .")
    return f"{nome_curto} - {cnpj_digitos}"


def _extrair_razao_social_home(texto_pagina: str, cnpj_formatado: str) -> str:
    """Extrai a razão social exibida no cabeçalho 'Empregador: CNPJ - RAZÃO SOCIAL' da Home."""
    match = re.search(rf"Empregador:\s*{re.escape(cnpj_formatado)}\s*-\s*([^\r\n]+)", texto_pagina)
    if match:
        return match.group(1).strip()
    return ""


def trocar_perfil_cnpj(page: Page, cnpj: str, timeout_ms: int = 20000) -> dict[str, str]:
    """
    Acessa 'Trocar Perfil/Módulo', seleciona Procurador PJ, verifica o CNPJ informado
    e clica no módulo 'Geral' para retornar à página inicial com o empregador ativo.
    Retorna dicionário com `cnpj_digitos`, `cnpj_formatado` e `razao_social`.
    """
    cnpj_digitos, cnpj_formatado = normalizar_cnpj(cnpj)
    logger.info(f"[PERFIL] Trocando para o CNPJ representado: {cnpj_formatado}")

    if "trocarperfil=true" not in (page.url or "").lower():
        btn_trocar = page.locator(SEL_TROCAR_PERFIL)
        btn_trocar.wait_for(state="visible", timeout=timeout_ms)
        btn_trocar.click()
        page.wait_for_url("**/Home/Index**", timeout=timeout_ms)

    select_perfil = page.locator(SEL_PERFIL_ACESSO)
    select_perfil.wait_for(state="visible", timeout=timeout_ms)
    select_perfil.select_option(label=OPCAO_PROCURADOR_PJ)

    campo_cnpj = page.locator(SEL_CAMPO_CNPJ)
    campo_cnpj.wait_for(state="visible", timeout=timeout_ms)
    campo_cnpj.click()
    campo_cnpj.fill("")
    # press_sequentially dispara eventos de teclado exigidos pela máscara jQuery do campo CNPJ
    campo_cnpj.press_sequentially(cnpj_digitos, delay=30)
    campo_cnpj.press("Tab")

    btn_verificar = page.locator(SEL_BTN_VERIFICAR_CNPJ)
    btn_verificar.wait_for(state="visible", timeout=timeout_ms)
    btn_verificar.click()

    # Pequena espera para iniciar a validação AJAX da procuração antes de checar networkidle
    page.wait_for_timeout(400)
    try:
        page.wait_for_load_state("networkidle", timeout=timeout_ms)
    except PlaywrightTimeoutError:
        pass

    erro_procuracao = coletar_erro_visivel(
        page,
        ("#procuradorCnpj-error", ".field-validation-error", ".validation-summary-errors", ".alert-danger"),
    )
    if erro_procuracao:
        raise RuntimeError(f"Falha ao verificar CNPJ {cnpj_formatado}: {erro_procuracao}")

    modulo_geral = page.locator(SEL_MODULO_GERAL)
    modulo_geral.wait_for(state="visible", timeout=timeout_ms)
    modulo_geral.click()

    page.wait_for_url("**/Home/Inicial**", timeout=timeout_ms)
    page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)

    texto_pagina = page.locator("body").inner_text()
    if cnpj_formatado not in texto_pagina:
        raise RuntimeError(
            f"O módulo Geral abriu, mas o CNPJ {cnpj_formatado} não apareceu como empregador ativo na Home."
        )

    razao_social = _extrair_razao_social_home(texto_pagina, cnpj_formatado)
    logger.info(f"[PERFIL] CNPJ {cnpj_formatado} ativo na Home ({razao_social or 'Razão social não exibida'}).")
    return {
        "cnpj_digitos": cnpj_digitos,
        "cnpj_formatado": cnpj_formatado,
        "razao_social": razao_social,
    }


def abrir_submenu_download(
    page: Page,
    seletor_submenu: str,
    url_glob_esperada: str | re.Pattern[str],
    timeout_ms: int = 20000,
) -> None:
    """Abre o menu suspenso 'Download' da barra superior e navega até o submenu informado."""
    menu_download = page.locator(SEL_MENU_DOWNLOAD)
    menu_download.wait_for(state="visible", timeout=timeout_ms)
    menu_download.hover()

    link_submenu = page.locator(seletor_submenu)
    if not link_submenu.is_visible():
        menu_download.click()

    link_submenu.wait_for(state="visible", timeout=5000)
    link_submenu.click()

    page.wait_for_url(url_glob_esperada, timeout=timeout_ms)
    page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)


def sair_portal_esocial(
    page: Page,
    timeout_ms: int = 10000,
    status_cb: Callable[[str], None] | None = None,
) -> bool:
    """
    Retorna para a tela inicial Home do portal eSocial, executa o logout clicando
    em 'SAIR' (#sairAplicacao) e confirma no modal 'Deseja realmente sair?' (botão 'Sair').
    """
    def _log(msg: str, nivel: str = "info") -> None:
        getattr(logger, nivel)(msg)
        if status_cb:
            status_cb(msg)

    try:
        if page.is_closed():
            _log("[SESSAO] Aba do portal já estava fechada ao tentar executar logout.", "warning")
            return False

        url_atual = page.url or ""
        if "esocial.gov.br" in url_atual.lower() and "/portal/home/inicial" not in url_atual.lower():
            url_home = urljoin(url_atual, "/portal/Home/Inicial")
            _log(f"[SESSAO] Retornando para a tela inicial Home ({url_home}) antes de sair...")
            page.goto(url_home, wait_until="domcontentloaded", timeout=timeout_ms)

        btn_sair = page.locator(f"{SEL_LINK_SAIR}:visible").first
        btn_sair.wait_for(state="visible", timeout=timeout_ms)

        _log("[SESSAO] Clicando em 'SAIR' (#sairAplicacao)...")
        btn_sair.click()

        dialog = page.get_by_role("dialog", name="Deseja realmente sair?").first
        dialog.wait_for(state="visible", timeout=timeout_ms)

        _log("[SESSAO] Confirmando modal 'Deseja realmente sair?' (botão 'Sair')...")
        dialog.get_by_role("button", name="Sair").first.click()

        try:
            page.wait_for_function(
                "() => document.body && document.body.innerText.toLowerCase().includes('sessão no sistema foi encerrada')",
                timeout=timeout_ms,
            )
        except PlaywrightTimeoutError:
            page.wait_for_load_state("domcontentloaded", timeout=5000)

        try:
            page.goto("about:blank", wait_until="domcontentloaded", timeout=5000)
        except Exception:
            pass

        logger.info("[SESSAO] Sessão encerrada com sucesso no portal.")
        return True
    except Exception as exc:
        _log(f"[SESSAO] Não foi possível concluir o logout via botão SAIR: {exc}", "warning")
        return False
