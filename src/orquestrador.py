from collections import Counter, defaultdict
from datetime import date, datetime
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
from src.logs_app import traduzir_erro_usuario
from src.perfil_esocial import (
    GovBrIndisponivelError,
    garantir_pagina_esocial,
    gerar_nome_pasta_empresa,
    sair_portal_esocial,
    trocar_perfil_cnpj,
    verificar_govbr_indisponivel,
)
from src.repositorio_sqlite import (
    DIAS_EXPIRACAO_LOTE,
    ESTADOS_FINAIS_ITEM,
    LIMITE_PEDIDOS_DIA_POR_CNPJ,
    RepositorioESocial,
)
from src.solicitacao_eventos import (
    DataLimitePortalError,
    abrir_nova_solicitacao_da_consulta,
    abrir_pagina_solicitacao,
    solicitar_todos_eventos_periodo,
)

logger = logging.getLogger("RoboESocial")
MAX_TENTATIVAS_GOVBR = 5
ESPERA_RECONEXAO_GOVBR_S = 5

CallbackStatus = Callable[[str], None]
CallbackProgresso = Callable[[int, int, str], None]


def _notificar(cb: CallbackStatus | None, msg: str) -> None:
    logger.info(msg, extra={"ocultar_ui_dev": True})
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
            _notificar(status_cb, "Encerrando sessão no portal eSocial...")
            logout_ok = sair_portal_esocial(pagina_alvo, status_cb=status_cb)
            if logout_ok:
                _notificar(status_cb, "Sessão no portal eSocial encerrada com sucesso.")
            else:
                _notificar(status_cb, "Aviso: não foi possível confirmar o encerramento da sessão antes de fechar o navegador.")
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

    playwright_mgr, browser, context, page = conectar_playwright_cdp(slow_mo_ms=80)
    pagina = garantir_pagina_esocial(context, page)
    verificar_govbr_indisponivel(pagina)
    return playwright_mgr, browser, context, pagina


def validar_limite_diario_por_cnpj(
    itens_config: list[dict[str, Any]],
    repo: RepositorioESocial,
) -> None:
    """Garante que nenhum CNPJ ultrapasse 100 pedidos no mesmo dia."""
    novos_por_cnpj = Counter(str(it["cnpj"]) for it in itens_config)
    ja_feitos = repo.contar_pedidos_hoje_por_cnpj(list(novos_por_cnpj.keys()))
    excedidos: list[str] = []
    for cnpj, qtd_nova in novos_por_cnpj.items():
        qtd_hoje = ja_feitos.get(cnpj, 0)
        if qtd_hoje + qtd_nova > LIMITE_PEDIDOS_DIA_POR_CNPJ:
            cnpj_fmt = f"{cnpj[:2]}.{cnpj[2:5]}.{cnpj[5:8]}/{cnpj[8:12]}-{cnpj[12:]}" if len(cnpj) == 14 else cnpj
            excedidos.append(f"{cnpj_fmt} (hoje: {qtd_hoje}, novos: {qtd_nova})")
    if excedidos:
        raise ValueError(
            f"Limite diário de {LIMITE_PEDIDOS_DIA_POR_CNPJ} pedidos/dia por CNPJ excedido: "
            + "; ".join(excedidos)
        )


def executar_lote_solicitacoes(
    certificado: str,
    itens_config: list[dict[str, Any]],
    repo: RepositorioESocial,
    cancelar_event: threading.Event,
    status_cb: CallbackStatus | None = None,
    progresso_cb: CallbackProgresso | None = None,
    ao_iniciar_login: Callable[[], None] | None = None,
    ao_finalizar_login: Callable[[], None] | None = None,
    data_limite_cb: Callable[[str], None] | None = None,
) -> int:
    """
    Cria o lote no SQLite, autentica no portal e executa a solicitação de eventos
    para cada CNPJ configurado, atualizando status e número do pedido no banco.
    """
    validar_limite_diario_por_cnpj(itens_config, repo)
    lote_id = repo.criar_lote(certificado=certificado, itens=itens_config)
    itens = repo.obter_itens_lote(lote_id)
    total = len(itens)
    _notificar(status_cb, f"Lote #{lote_id} registrado com {total} empresa(s).")

    com_ok = _inicializar_com_thread()
    indice_atual = 0
    tentativas_govbr = 0
    numeros_por_cnpj: dict[str, set[str]] = defaultdict(set)
    data_limite_descoberta: date | None = None
    data_limite_str = ""

    def _registrar_data_limite(dl_str: str) -> None:
        nonlocal data_limite_descoberta, data_limite_str
        if not dl_str:
            return
        try:
            dl = datetime.strptime(dl_str, "%d/%m/%Y").date()
        except ValueError:
            return
        if data_limite_descoberta != dl:
            data_limite_descoberta = dl
            data_limite_str = dl_str
            _notificar(status_cb, f"[PORTAL] Data limite para solicitações identificada: {dl_str}.")
            if data_limite_cb:
                data_limite_cb(dl_str)

    def _periodo_excede_limite(it: dict[str, Any], dl: date) -> bool:
        try:
            d1 = datetime.strptime(it["data_inicio"], "%d/%m/%Y").date()
            d2 = datetime.strptime(it["data_fim"], "%d/%m/%Y").date()
            return d1 > dl or d2 > dl
        except ValueError:
            return False

    try:
        while indice_atual < total:
            if cancelar_event.is_set():
                for rest in itens[indice_atual:]:
                    repo.atualizar_item_solicitacao(
                        rest["id"], status="Cancelado", detalhe_status="Execução cancelada pelo usuário."
                    )
                _notificar(status_cb, "Execução cancelada pelo usuário.")
                break

            playwright_mgr = browser = context = page = None
            reiniciar_por_govbr = False

            try:
                playwright_mgr, browser, context, page = _conectar_sessao_autenticada(
                    certificado,
                    cancelar_event,
                    status_cb,
                    ao_iniciar_login=ao_iniciar_login,
                    ao_finalizar_login=ao_finalizar_login,
                )
                cnpj_ativo: str | None = None
                razao_ativa = ""

                while indice_atual < total:
                    if cancelar_event.is_set():
                        for rest in itens[indice_atual:]:
                            repo.atualizar_item_solicitacao(
                                rest["id"],
                                status="Cancelado",
                                detalhe_status="Execução cancelada pelo usuário.",
                            )
                        _notificar(status_cb, "Execução cancelada pelo usuário.")
                        indice_atual = total
                        break

                    item = itens[indice_atual]
                    idx = indice_atual + 1
                    cnpj_fmt = item["cnpj_formatado"]
                    if progresso_cb:
                        progresso_cb(idx - 1, total, f"Processando {cnpj_fmt} ({idx}/{total})")

                    if data_limite_descoberta is not None and _periodo_excede_limite(
                        item, data_limite_descoberta
                    ):
                        detalhe_lim = (
                            f"Data informada ({item['data_inicio']} a {item['data_fim']}) "
                            f"excede a data limite do portal ({data_limite_str})."
                        )
                        repo.atualizar_item_solicitacao(
                            item_id=item["id"],
                            status="Data inválida",
                            detalhe_status=detalhe_lim,
                        )
                        _notificar(status_cb, f"[{idx}/{total}] {cnpj_fmt} -> Data inválida ({detalhe_lim})")
                        indice_atual += 1
                        if progresso_cb:
                            progresso_cb(idx, total, f"Concluído {idx}/{total}")
                        continue

                    razao = item.get("razao_social") or ""
                    try:
                        verificar_govbr_indisponivel(page)
                        if item["cnpj_digitos"] != cnpj_ativo:
                            _notificar(status_cb, f"[{idx}/{total}] Trocando perfil para {cnpj_fmt}...")
                            perfil = trocar_perfil_cnpj(page, cnpj=item["cnpj_digitos"])
                            verificar_govbr_indisponivel(page)
                            cnpj_ativo = item["cnpj_digitos"]
                            razao_ativa = perfil.get("razao_social") or razao
                            razao = razao_ativa
                            if razao:
                                repo.upsert_empresa(item["cnpj_digitos"], razao)
                            abrir_pagina_solicitacao(page)
                        else:
                            razao = razao_ativa or razao
                            _notificar(status_cb, f"[{idx}/{total}] Nova solicitação para {cnpj_fmt}...")
                            abrir_nova_solicitacao_da_consulta(page)

                        verificar_govbr_indisponivel(page)
                        res = solicitar_todos_eventos_periodo(
                            page=page,
                            data_inicio=item["data_inicio"],
                            data_fim=item["data_fim"],
                            hora_inicio=item.get("hora_inicio"),
                            hora_fim=item.get("hora_fim"),
                            salvar=True,
                            numeros_ja_conhecidos=numeros_por_cnpj[item["cnpj_digitos"]],
                        )
                        if res.get("data_limite"):
                            _registrar_data_limite(res["data_limite"])
                        verificar_govbr_indisponivel(page)
                        num_pedido = res.get("numero_solicitacao") or ""
                        if num_pedido:
                            numeros_por_cnpj[item["cnpj_digitos"]].add(num_pedido)

                        if res.get("pedido_existente"):
                            status_item = str(res.get("situacao_portal") or "Solicitado").strip() or "Solicitado"
                            msg_user = (
                                f"[{idx}/{total}] {cnpj_fmt}: pedido já existente localizado "
                                f"(pedido: {num_pedido} - {status_item})."
                            )
                        else:
                            status_item = "Solicitado"
                            msg_user = (
                                f"[{idx}/{total}] {cnpj_fmt} -> Solicitado "
                                f"(pedido: {num_pedido or 'não capturado'})."
                            )

                        repo.atualizar_item_solicitacao(
                            item_id=item["id"],
                            status=status_item,
                            numero_solicitacao=num_pedido,
                            detalhe_status=res.get("mensagem") or "Solicitação enviada.",
                            razao_social=razao,
                            pedido_existente=bool(res.get("pedido_existente")),
                        )
                        _notificar(status_cb, msg_user)
                        tentativas_govbr = 0
                        indice_atual += 1
                        if progresso_cb:
                            progresso_cb(idx, total, f"Concluído {idx}/{total}")
                    except DataLimitePortalError as exc:
                        if exc.data_limite:
                            _registrar_data_limite(exc.data_limite)
                        repo.atualizar_item_solicitacao(
                            item_id=item["id"],
                            status="Data inválida",
                            detalhe_status=str(exc),
                            razao_social=razao,
                        )
                        logger.warning(f"[{idx}/{total}] {cnpj_fmt} -> Data inválida: {exc}")
                        _notificar(
                            status_cb,
                            f"[{idx}/{total}] {cnpj_fmt}: período fora da data limite do portal.",
                        )
                        tentativas_govbr = 0
                        indice_atual += 1
                        if progresso_cb:
                            progresso_cb(idx, total, f"Concluído {idx}/{total}")
                    except GovBrIndisponivelError:
                        raise
                    except Exception as exc:
                        verificar_govbr_indisponivel(page)
                        repo.atualizar_item_solicitacao(
                            item_id=item["id"],
                            status="Erro na solicitação",
                            detalhe_status=str(exc),
                        )
                        logger.exception(f"[{idx}/{total}] Erro técnico em {cnpj_fmt}: {exc}")
                        _notificar(
                            status_cb,
                            f"[{idx}/{total}] {cnpj_fmt}: {traduzir_erro_usuario(exc, 'a solicitação')}",
                        )
                        indice_atual += 1
                        if progresso_cb:
                            progresso_cb(idx, total, f"Concluído {idx}/{total}")
            except GovBrIndisponivelError as exc:
                tentativas_govbr += 1
                item_parado = itens[indice_atual]
                cnpj_parado = item_parado["cnpj_formatado"]
                if tentativas_govbr >= MAX_TENTATIVAS_GOVBR:
                    repo.atualizar_item_solicitacao(
                        item_id=item_parado["id"],
                        status="Erro na solicitação",
                        detalhe_status=f"{exc} (limite de {MAX_TENTATIVAS_GOVBR} tentativas atingido)",
                    )
                    logger.error(
                        f"[GOV.BR INDISPONÍVEL] Limite de {MAX_TENTATIVAS_GOVBR} tentativas atingido em {cnpj_parado}: {exc}"
                    )
                    _notificar(
                        status_cb,
                        f"Portal gov.br indisponível após {MAX_TENTATIVAS_GOVBR} tentativas em {cnpj_parado}. Execução finalizada.",
                    )
                    raise GovBrIndisponivelError(
                        f"eSocial está indisponível após {MAX_TENTATIVAS_GOVBR} tentativas."
                    ) from exc
                reiniciar_por_govbr = True
                logger.warning(
                    f"[GOV.BR INDISPONÍVEL] {exc} | Retomando {cnpj_parado} "
                    f"(tentativa {tentativas_govbr}/{MAX_TENTATIVAS_GOVBR})"
                )
                _notificar(
                    status_cb,
                    f"Portal gov.br indisponível. Retomando a partir de "
                    f"{cnpj_parado} (tentativa {tentativas_govbr}/{MAX_TENTATIVAS_GOVBR})...",
                )
            finally:
                _encerrar_sessao_e_navegador(
                    playwright_mgr, browser, context, page, status_cb=status_cb
                )

            if reiniciar_por_govbr and not cancelar_event.is_set():
                cancelar_event.wait(ESPERA_RECONEXAO_GOVBR_S)
    finally:
        _finalizar_com_thread(com_ok)

    return lote_id


def executar_consulta_lote_downloads(
    lote_id: int,
    pasta_destino: Path | str,
    repo: RepositorioESocial,
    cancelar_event: threading.Event,
    apenas_pendentes: bool = True,
    status_cb: CallbackStatus | None = None,
    progresso_cb: CallbackProgresso | None = None,
    ao_iniciar_login: Callable[[], None] | None = None,
    ao_finalizar_login: Callable[[], None] | None = None,
) -> dict[str, int]:
    """
    Autentica com o certificado do lote, consulta cada CNPJ na aba Download -> Consulta,
    baixa os pedidos 'Disponível para Baixar' organizados por nome da empresa e atualiza o SQLite
    imediatamente após cada item.
    Itens em estados finais definitivos (ex.: erro na solicitação, cancelado, indisponível,
    sem registros, nenhum evento encontrado, ou já baixado em disco) são ignorados.
    """
    repo.expirar_lotes_antigos(DIAS_EXPIRACAO_LOTE)
    lotes = [l for l in repo.listar_lotes_resumo() if l["id"] == lote_id]
    if not lotes:
        raise ValueError(f"Lote #{lote_id} não encontrado no banco.")
    lote = lotes[0]

    try:
        dt_lote = datetime.strptime(str(lote["criado_em"])[:10], "%Y-%m-%d").date()
        dias_lote = (datetime.now().date() - dt_lote).days
    except ValueError:
        dias_lote = 0

    if dias_lote >= DIAS_EXPIRACAO_LOTE:
        raise ValueError(
            f"Lote #{lote_id} possui {dias_lote} dia(s) e excedeu o prazo máximo de "
            f"{DIAS_EXPIRACAO_LOTE} dias para consulta."
        )
    lote_com_7_dias = dias_lote == 7

    itens_brutos = repo.obter_itens_lote(lote_id)
    finais_sem_arquivo = {s.lower() for s in ESTADOS_FINAIS_ITEM if s != "Baixado"}
    itens: list[dict[str, Any]] = []
    pulados_finais = 0
    pulados_baixados = 0
    for item in itens_brutos:
        status_norm = str(item.get("status") or "").strip().lower()
        arq_existente = str(item.get("arquivo_baixado") or "").strip()
        if status_norm in finais_sem_arquivo:
            pulados_finais += 1
            continue
        if status_norm == "baixado" or bool(arq_existente):
            if apenas_pendentes or (arq_existente and Path(arq_existente).exists()):
                pulados_baixados += 1
                continue
        itens.append(item)

    if not itens:
        raise ValueError(
            f"Nenhum item elegível para consulta no Lote #{lote_id} (todos finalizados ou já baixados)."
        )

    if pulados_finais:
        _notificar(
            status_cb,
            f"Pulando {pulados_finais} item(ns) já finalizados no Lote #{lote_id}.",
        )
    if pulados_baixados:
        _notificar(
            status_cb,
            f"Pulando {pulados_baixados} item(ns) já baixado(s) no Lote #{lote_id}.",
        )

    grupos_por_cnpj: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in itens:
        grupos_por_cnpj[item["cnpj_digitos"]].append(item)

    grupos_lista = list(grupos_por_cnpj.items())
    total_grupos = len(grupos_lista)
    baixados_agora = 0
    atualizados = 0

    com_ok = _inicializar_com_thread()
    indice_atual = 0
    tentativas_govbr = 0
    numeros_por_cnpj: dict[str, set[str]] = defaultdict(set)

    try:
        while indice_atual < total_grupos:
            if cancelar_event.is_set():
                _notificar(status_cb, "Consulta cancelada pelo usuário.")
                break

            playwright_mgr = browser = context = page = None
            reiniciar_por_govbr = False

            try:
                playwright_mgr, browser, context, page = _conectar_sessao_autenticada(
                    lote["certificado"],
                    cancelar_event,
                    status_cb,
                    ao_iniciar_login=ao_iniciar_login,
                    ao_finalizar_login=ao_finalizar_login,
                )

                while indice_atual < total_grupos:
                    if cancelar_event.is_set():
                        _notificar(status_cb, "Consulta cancelada pelo usuário.")
                        indice_atual = total_grupos
                        break

                    cnpj_digitos, itens_cnpj = grupos_lista[indice_atual]
                    idx = indice_atual + 1
                    cnpj_fmt = itens_cnpj[0]["cnpj_formatado"]
                    if progresso_cb:
                        progresso_cb(idx - 1, total_grupos, f"Consultando {cnpj_fmt} ({idx}/{total_grupos})")

                    ids_atualizados_cnpj: set[int] = set()
                    try:
                        verificar_govbr_indisponivel(page)
                        _notificar(status_cb, f"[{idx}/{total_grupos}] Trocando perfil para {cnpj_fmt}...")
                        perfil = trocar_perfil_cnpj(page, cnpj=cnpj_digitos)
                        verificar_govbr_indisponivel(page)
                        razao = perfil.get("razao_social") or itens_cnpj[0].get("razao_social") or ""
                        if razao:
                            repo.upsert_empresa(cnpj_digitos, razao)

                        nome_pasta = gerar_nome_pasta_empresa(razao, cnpj_digitos)
                        pasta_empresa = Path(pasta_destino) / nome_pasta

                        abrir_pagina_consulta(page)
                        verificar_govbr_indisponivel(page)
                        tem_tabela = executar_consulta_todas_solicitacoes(page)
                        verificar_govbr_indisponivel(page)

                        if not tem_tabela:
                            for it in itens_cnpj:
                                repo.atualizar_item_download(
                                    item_id=it["id"],
                                    status="Sem registros",
                                    detalhe_status="Nenhuma solicitação retornada na tabela Consulta.",
                                )
                                ids_atualizados_cnpj.add(int(it["id"]))
                                atualizados += 1
                        else:
                            def _ao_atualizar_item(res: dict[str, Any]) -> None:
                                nonlocal baixados_agora, atualizados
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
                                ids_atualizados_cnpj.add(int(res["item_id"]))
                                atualizados += 1
                                if res.get("baixado_agora") or (
                                    res["status"] == "Baixado"
                                    and "já baixado" not in res["detalhe_status"].lower()
                                ):
                                    baixados_agora += 1

                            consultar_e_baixar_itens_lote(
                                page=page,
                                itens_lote=itens_cnpj,
                                pasta_empresa=pasta_empresa,
                                lote_com_7_dias=lote_com_7_dias,
                                on_item_atualizado=_ao_atualizar_item,
                            )
                            verificar_govbr_indisponivel(page)
                            _notificar(status_cb, f"[{idx}/{total_grupos}] {cnpj_fmt} consultado.")

                        tentativas_govbr = 0
                        indice_atual += 1
                        if progresso_cb:
                            progresso_cb(idx, total_grupos, f"Concluído {idx}/{total_grupos}")
                    except GovBrIndisponivelError:
                        raise
                    except Exception as exc:
                        verificar_govbr_indisponivel(page)
                        for it in itens_cnpj:
                            if int(it["id"]) in ids_atualizados_cnpj:
                                continue
                            repo.atualizar_item_download(
                                item_id=it["id"],
                                status="Erro na consulta",
                                detalhe_status=str(exc),
                            )
                        logger.exception(f"[{idx}/{total_grupos}] Erro técnico ao consultar {cnpj_fmt}: {exc}")
                        _notificar(
                            status_cb,
                            f"[{idx}/{total_grupos}] {cnpj_fmt}: {traduzir_erro_usuario(exc, 'a consulta')}",
                        )
                        indice_atual += 1
                        if progresso_cb:
                            progresso_cb(idx, total_grupos, f"Concluído {idx}/{total_grupos}")
            except GovBrIndisponivelError as exc:
                tentativas_govbr += 1
                _, itens_parados = grupos_lista[indice_atual]
                cnpj_parado = itens_parados[0]["cnpj_formatado"]
                if tentativas_govbr >= MAX_TENTATIVAS_GOVBR:
                    for it in itens_parados:
                        if int(it["id"]) in ids_atualizados_cnpj:
                            continue
                        repo.atualizar_item_download(
                            item_id=it["id"],
                            status="Erro na consulta",
                            detalhe_status=f"{exc} (limite de {MAX_TENTATIVAS_GOVBR} tentativas atingido)",
                        )
                    logger.error(
                        f"[GOV.BR INDISPONÍVEL] Limite de {MAX_TENTATIVAS_GOVBR} tentativas atingido em {cnpj_parado}: {exc}"
                    )
                    _notificar(
                        status_cb,
                        f"Portal gov.br indisponível após {MAX_TENTATIVAS_GOVBR} tentativas em {cnpj_parado}. Execução finalizada.",
                    )
                    raise GovBrIndisponivelError(
                        f"eSocial está indisponível após {MAX_TENTATIVAS_GOVBR} tentativas."
                    ) from exc
                reiniciar_por_govbr = True
                logger.warning(
                    f"[GOV.BR INDISPONÍVEL] {exc} | Retomando {cnpj_parado} "
                    f"(tentativa {tentativas_govbr}/{MAX_TENTATIVAS_GOVBR})"
                )
                _notificar(
                    status_cb,
                    f"Portal gov.br indisponível. Retomando a partir de "
                    f"{cnpj_parado} (tentativa {tentativas_govbr}/{MAX_TENTATIVAS_GOVBR})...",
                )
            finally:
                _encerrar_sessao_e_navegador(
                    playwright_mgr, browser, context, page, status_cb=status_cb
                )

            if reiniciar_por_govbr and not cancelar_event.is_set():
                cancelar_event.wait(ESPERA_RECONEXAO_GOVBR_S)

        repo.marcar_consulta_lote(lote_id, pasta_destino=str(pasta_destino))
    finally:
        _finalizar_com_thread(com_ok)

    return {"baixados": baixados_agora, "atualizados": atualizados}
