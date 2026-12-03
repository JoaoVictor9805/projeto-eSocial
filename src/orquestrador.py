from collections import defaultdict
import logging
import threading
from pathlib import Path
from typing import Any, Callable

from src.download_eventos import (
    abrir_pagina_consulta,
    consultar_e_baixar_itens_lote,
    executar_consulta_todas_solicitacoes,
)
from src.login_govbr import autenticar_com_certificado, conectar_playwright_cdp, fechar_navegador
from src.perfil_esocial import (
    garantir_pagina_esocial,
    gerar_nome_pasta_empresa,
    sair_portal_esocial,
    trocar_perfil_cnpj,
)
from src.repositorio_sqlite import RepositorioESocial
from src.solicitacao_eventos import abrir_pagina_solicitacao, solicitar_todos_eventos_periodo

logger = logging.getLogger("RoboESocial")

CallbackStatus = Callable[[str], None]
CallbackProgresso = Callable[[int, int, str], None]


def _notificar(cb: CallbackStatus | None, msg: str) -> None:
    logger.info(msg)
    if cb:
        cb(msg)


def _inicializar_com_thread() -> bool:
    """Inicializa COM (STA) na thread de trabalho para chamadas UIA do pywinauto."""
    try:
        import comtypes

        comtypes.CoInitialize()
        return True
    except Exception:
        return False


def _finalizar_com_thread(inicializado: bool) -> None:
    """Libera o contexto COM inicializado na thread de trabalho."""
    if not inicializado:
        return
    try:
        import comtypes

        comtypes.CoUninitialize()
    except Exception:
        pass


def _encerrar_sessao_e_navegador(
    playwright_mgr,
    browser,
    context,
    page,
    status_cb: CallbackStatus | None = None,
) -> None:
    """Faz logout limpo no portal (se a aba estiver aberta) e fecha o Chrome por completo."""
    try:
        pagina_alvo = page
        if (pagina_alvo is None or pagina_alvo.is_closed()) and context is not None:
            for aba in getattr(context, "pages", []):
                try:
                    if not aba.is_closed() and "esocial.gov.br" in (aba.url or "").lower():
                        pagina_alvo = aba
                        break
                except Exception:
                    continue

        if pagina_alvo is not None:
            _notificar(status_cb, "Encerrando sessão no portal eSocial (SAIR)...")
            logout_ok = sair_portal_esocial(pagina_alvo, status_cb=status_cb)
            if logout_ok:
                _notificar(status_cb, "Sessão no portal eSocial encerrada com sucesso.")
            else:
                _notificar(status_cb, "Aviso: não foi possível confirmar o logout via botão SAIR antes de fechar o navegador.")
    finally:
        fechar_navegador(browser=browser, context=context, page=page)
        if playwright_mgr is not None:
            playwright_mgr.stop()


def _conectar_sessao_autenticada(
    certificado: str,
    cancelar_event: threading.Event,
    status_cb: CallbackStatus | None,
    ao_iniciar_login: Callable[[], None] | None = None,
    ao_finalizar_login: Callable[[], None] | None = None,
):
    """Realiza (ou reaproveita) o login com certificado e conecta o Playwright via CDP."""
    _notificar(status_cb, f"Autenticando com certificado '{certificado}'...")
    if ao_iniciar_login:
        ao_iniciar_login()
    try:
        res_login = autenticar_com_certificado(
            cert_alvo=certificado,
            stop_event=cancelar_event,
            status_callback=lambda m: _notificar(status_cb, m),
        )
    finally:
        if ao_finalizar_login:
            ao_finalizar_login()

    if not res_login.sucesso:
        raise RuntimeError(f"Falha no login ({res_login.status}): {res_login.mensagem}")

    playwright_mgr, browser, context, page = conectar_playwright_cdp(slow_mo_ms=2000)
    pagina = garantir_pagina_esocial(context, page)
    return playwright_mgr, browser, context, pagina


def executar_lote_solicitacoes(
    certificado: str,
    itens_config: list[dict[str, Any]],
    repo: RepositorioESocial,
    cancelar_event: threading.Event,
    status_cb: CallbackStatus | None = None,
    progresso_cb: CallbackProgresso | None = None,
    ao_iniciar_login: Callable[[], None] | None = None,
    ao_finalizar_login: Callable[[], None] | None = None,
) -> int:
    """
    Cria o lote no SQLite, autentica no portal e executa a solicitação de eventos
    para cada CNPJ configurado, atualizando status e número do pedido no banco.
    """
    lote_id = repo.criar_lote(certificado=certificado, itens=itens_config)
    itens = repo.obter_itens_lote(lote_id)
    total = len(itens)
    _notificar(status_cb, f"Lote #{lote_id} registrado com {total} empresa(s).")

    com_ok = _inicializar_com_thread()
    playwright_mgr = browser = context = page = None
    try:
        playwright_mgr, browser, context, page = _conectar_sessao_autenticada(
            certificado,
            cancelar_event,
            status_cb,
            ao_iniciar_login=ao_iniciar_login,
            ao_finalizar_login=ao_finalizar_login,
        )

        for idx, item in enumerate(itens, start=1):
            if cancelar_event.is_set():
                repo.atualizar_item_solicitacao(
                    item["id"], status="Cancelado", detalhe_status="Execução cancelada pelo usuário."
                )
                _notificar(status_cb, "Execução cancelada pelo usuário.")
                break

            cnpj_fmt = item["cnpj_formatado"]
            if progresso_cb:
                progresso_cb(idx - 1, total, f"Processando {cnpj_fmt} ({idx}/{total})")

            try:
                _notificar(status_cb, f"[{idx}/{total}] Trocando perfil para {cnpj_fmt}...")
                perfil = trocar_perfil_cnpj(page, cnpj=item["cnpj_digitos"])
                razao = perfil.get("razao_social") or item.get("razao_social") or ""
                if razao:
                    repo.upsert_empresa(item["cnpj_digitos"], razao)

                abrir_pagina_solicitacao(page)
                res = solicitar_todos_eventos_periodo(
                    page=page,
                    data_inicio=item["data_inicio"],
                    data_fim=item["data_fim"],
                    hora_inicio=item.get("hora_inicio"),
                    hora_fim=item.get("hora_fim"),
                    salvar=True,
                )
                num_pedido = res.get("numero_solicitacao") or ""
                repo.atualizar_item_solicitacao(
                    item_id=item["id"],
                    status="Solicitado",
                    numero_solicitacao=num_pedido,
                    detalhe_status=res.get("mensagem") or "Solicitação enviada.",
                    razao_social=razao,
                )
                _notificar(
                    status_cb,
                    f"[{idx}/{total}] {cnpj_fmt} -> Solicitado (pedido: {num_pedido or 'não capturado'}).",
                )
            except Exception as exc:
                repo.atualizar_item_solicitacao(
                    item_id=item["id"],
                    status="Erro",
                    detalhe_status=str(exc),
                )
                _notificar(status_cb, f"[{idx}/{total}] Erro em {cnpj_fmt}: {exc}")

            if progresso_cb:
                progresso_cb(idx, total, f"Concluído {idx}/{total}")
    finally:
        _encerrar_sessao_e_navegador(playwright_mgr, browser, context, page, status_cb=status_cb)
        _finalizar_com_thread(com_ok)

    return lote_id


def executar_consulta_lote_downloads(
    lote_id: int,
    pasta_destino: Path | str,
    repo: RepositorioESocial,
    cancelar_event: threading.Event,
    status_cb: CallbackStatus | None = None,
    progresso_cb: CallbackProgresso | None = None,
    ao_iniciar_login: Callable[[], None] | None = None,
    ao_finalizar_login: Callable[[], None] | None = None,
) -> dict[str, int]:
    """
    Autentica com o certificado do lote, consulta cada CNPJ na aba Download -> Consulta,
    baixa os pedidos 'Disponível para Baixar' organizados por nome da empresa e atualiza o SQLite.
    """
    lotes = [l for l in repo.listar_lotes_resumo() if l["id"] == lote_id]
    if not lotes:
        raise ValueError(f"Lote #{lote_id} não encontrado no banco.")
    lote = lotes[0]

    itens = repo.obter_itens_lote(lote_id)
    grupos_por_cnpj: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in itens:
        grupos_por_cnpj[item["cnpj_digitos"]].append(item)

    total_grupos = len(grupos_por_cnpj)
    baixados_agora = 0
    atualizados = 0

    com_ok = _inicializar_com_thread()
    playwright_mgr = browser = context = page = None
    try:
        playwright_mgr, browser, context, page = _conectar_sessao_autenticada(
            lote["certificado"],
            cancelar_event,
            status_cb,
            ao_iniciar_login=ao_iniciar_login,
            ao_finalizar_login=ao_finalizar_login,
        )

        for idx, (cnpj_digitos, itens_cnpj) in enumerate(grupos_por_cnpj.items(), start=1):
            if cancelar_event.is_set():
                _notificar(status_cb, "Consulta cancelada pelo usuário.")
                break

            cnpj_fmt = itens_cnpj[0]["cnpj_formatado"]
            if progresso_cb:
                progresso_cb(idx - 1, total_grupos, f"Consultando {cnpj_fmt} ({idx}/{total_grupos})")

            try:
                _notificar(status_cb, f"[{idx}/{total_grupos}] Trocando perfil para {cnpj_fmt}...")
                perfil = trocar_perfil_cnpj(page, cnpj=cnpj_digitos)
                razao = perfil.get("razao_social") or itens_cnpj[0].get("razao_social") or ""
                if razao:
                    repo.upsert_empresa(cnpj_digitos, razao)

                nome_pasta = gerar_nome_pasta_empresa(razao, cnpj_digitos)
                pasta_empresa = Path(pasta_destino) / nome_pasta

                abrir_pagina_consulta(page)
                tem_tabela = executar_consulta_todas_solicitacoes(page)
                if not tem_tabela:
                    for it in itens_cnpj:
                        repo.atualizar_item_download(
                            item_id=it["id"],
                            status="Sem registros",
                            detalhe_status="Nenhuma solicitação retornada na tabela Consulta.",
                        )
                        atualizados += 1
                    continue

                resultados = consultar_e_baixar_itens_lote(
                    page=page,
                    itens_lote=itens_cnpj,
                    pasta_empresa=pasta_empresa,
                )
                for res in resultados:
                    if res.get("numero_solicitacao"):
                        repo.atualizar_item_solicitacao(
                            item_id=res["item_id"],
                            status=res["status"],
                            numero_solicitacao=res["numero_solicitacao"],
                            detalhe_status=res["detalhe_status"],
                            razao_social=razao,
                        )
                    repo.atualizar_item_download(
                        item_id=res["item_id"],
                        status=res["status"],
                        detalhe_status=res["detalhe_status"],
                        arquivo_baixado=res.get("arquivo_baixado") or "",
                    )
                    atualizados += 1
                    if res["status"] == "Baixado" and "já baixado" not in res["detalhe_status"].lower():
                        baixados_agora += 1

                _notificar(status_cb, f"[{idx}/{total_grupos}] {cnpj_fmt} consultado.")
            except Exception as exc:
                for it in itens_cnpj:
                    repo.atualizar_item_download(
                        item_id=it["id"],
                        status="Erro na consulta",
                        detalhe_status=str(exc),
                    )
                _notificar(status_cb, f"[{idx}/{total_grupos}] Erro ao consultar {cnpj_fmt}: {exc}")

            if progresso_cb:
                progresso_cb(idx, total_grupos, f"Concluído {idx}/{total_grupos}")

        repo.marcar_consulta_lote(lote_id, pasta_destino=str(pasta_destino))
    finally:
        _encerrar_sessao_e_navegador(playwright_mgr, browser, context, page, status_cb=status_cb)
        _finalizar_com_thread(com_ok)

    return {"baixados": baixados_agora, "atualizados": atualizados}
