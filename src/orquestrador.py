from collections import Counter, defaultdict
from datetime import date, datetime
import logging
import threading
from pathlib import Path
from typing import Any, Callable

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from src.download_eventos import (
    abrir_pagina_consulta,
    consultar_e_baixar_itens_lote,
    executar_consulta_todas_solicitacoes,
)
from src.login_govbr import autenticar_com_certificado, conectar_playwright_cdp, fechar_navegador
from src.logs_app import traduzir_erro_usuario
from src.perfil_esocial import (
    GovBrIndisponivelError,
    PortalInstabilidadeError,
    garantir_pagina_esocial,
    gerar_nome_pasta_empresa,
    recuperar_pagina_portal,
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
    PedidoExistenteNaoLocalizadoError,
    _localizar_pedido_existente_consulta,
    abrir_nova_solicitacao_da_consulta,
    abrir_pagina_solicitacao,
    solicitar_todos_eventos_periodo,
)

logger = logging.getLogger("RoboESocial")
MAX_TENTATIVAS_GOVBR = 5
ESPERA_RECONEXAO_GOVBR_S = 5
MAX_TENTATIVAS_INSTABILIDADE_ITEM = 3
ESPERA_RECUPERACAO_PORTAL_S = 5
SOLICITACOES_POR_CICLO_NAVEGADOR = 24
EMPRESAS_POR_CICLO_CONSULTA = 12

CallbackStatus = Callable[[str], None]
CallbackProgresso = Callable[[int, int, str], None]


def _notificar(cb: CallbackStatus | None, msg: str) -> None:
    logger.info(msg, extra={"ocultar_ui_dev": True})
    if cb:
        cb(msg)


def _eh_erro_transitorio_portal(exc: BaseException) -> bool:
    """Identifica falhas transitórias de lentidão/modal interno do portal eSocial."""
    if isinstance(exc, (PortalInstabilidadeError, PlaywrightTimeoutError)):
        return True
    nome = type(exc).__name__.lower()
    msg = str(exc or "").lower()
    return "timeout" in nome or "timeout" in msg or "timed out" in msg


def _tentar_recuperar_pedido_pos_instabilidade(
    page,
    item: dict[str, Any],
    numeros_conhecidos: set[str],
) -> dict[str, str] | None:
    """
    Após timeout ou modal de erro ao salvar, verifica na Consulta se o portal chegou
    a registrar a solicitação antes de decidir por uma nova tentativa.
    """
    try:
        recuperar_pagina_portal(page)
        verificar_govbr_indisponivel(page)
        mesmo_dia = str(item.get("data_inicio") or "") == str(item.get("data_fim") or "")
        return _localizar_pedido_existente_consulta(
            page=page,
            dt_ini=str(item["data_inicio"]),
            dt_fim=str(item["data_fim"]),
            hora_ini=item.get("hora_inicio") if mesmo_dia else None,
            hora_fim=item.get("hora_fim") if mesmo_dia else None,
            numeros_ja_conhecidos=numeros_conhecidos,
        )
    except GovBrIndisponivelError:
        raise
    except Exception as rec_exc:
        logger.debug(f"[RECUPERACAO] Não foi possível verificar pedido após instabilidade: {rec_exc}")
        return None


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

    playwright_mgr, browser, context, page = conectar_playwright_cdp()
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
    tentativas_item = 0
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
            processados_na_sessao = 0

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

                def _verificar_ciclo_navegador() -> bool:
                    nonlocal processados_na_sessao
                    processados_na_sessao += 1
                    if (
                        processados_na_sessao >= SOLICITACOES_POR_CICLO_NAVEGADOR
                        and indice_atual < total
                        and not cancelar_event.is_set()
                    ):
                        _notificar(
                            status_cb,
                            f"[SESSAO] Ciclo de {SOLICITACOES_POR_CICLO_NAVEGADOR} solicitações concluído. "
                            "Reiniciando navegador graciosamente...",
                        )
                        return True
                    return False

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
                        tentativas_item = 0
                        indice_atual += 1
                        if progresso_cb:
                            progresso_cb(idx, total, f"Concluído {idx}/{total}")
                        if _verificar_ciclo_navegador():
                            break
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
                        tentativas_item = 0
                        indice_atual += 1
                        if progresso_cb:
                            progresso_cb(idx, total, f"Concluído {idx}/{total}")
                        if _verificar_ciclo_navegador():
                            break
                    except PedidoExistenteNaoLocalizadoError as exc:
                        tentativas_govbr = 0
                        tentativas_item = 0
                        repo.atualizar_item_solicitacao(
                            item_id=item["id"],
                            status="Não localizado",
                            detalhe_status=str(exc),
                            razao_social=razao,
                        )
                        logger.warning(f"[{idx}/{total}] {cnpj_fmt} -> {exc}")
                        _notificar(
                            status_cb,
                            f"[{idx}/{total}] {cnpj_fmt}: solicitação não encontrada.",
                        )
                        indice_atual += 1
                        if progresso_cb:
                            progresso_cb(idx, total, f"Concluído {idx}/{total}")
                        if _verificar_ciclo_navegador():
                            break
                    except GovBrIndisponivelError:
                        raise
                    except Exception as exc:
                        verificar_govbr_indisponivel(page)
                        if _eh_erro_transitorio_portal(exc) and not cancelar_event.is_set():
                            existente = _tentar_recuperar_pedido_pos_instabilidade(
                                page=page,
                                item=item,
                                numeros_conhecidos=numeros_por_cnpj[item["cnpj_digitos"]],
                            )
                            if existente is not None:
                                num_rec = existente["numero_solicitacao"]
                                sit_rec = existente["situacao"] or "Solicitado"
                                if num_rec:
                                    numeros_por_cnpj[item["cnpj_digitos"]].add(num_rec)
                                repo.atualizar_item_solicitacao(
                                    item_id=item["id"],
                                    status=sit_rec,
                                    numero_solicitacao=num_rec,
                                    detalhe_status="Solicitação confirmada na Consulta após instabilidade no portal.",
                                    razao_social=razao,
                                )
                                _notificar(
                                    status_cb,
                                    f"[{idx}/{total}] {cnpj_fmt}: solicitação confirmada na Consulta após instabilidade (pedido: {num_rec} - {sit_rec}).",
                                )
                                tentativas_govbr = 0
                                tentativas_item = 0
                                indice_atual += 1
                                if progresso_cb:
                                    progresso_cb(idx, total, f"Concluído {idx}/{total}")
                                if _verificar_ciclo_navegador():
                                    break
                                continue

                            if tentativas_item + 1 < MAX_TENTATIVAS_INSTABILIDADE_ITEM:
                                tentativas_item += 1
                                logger.warning(
                                    f"[{idx}/{total}] Instabilidade/timeout em {cnpj_fmt} "
                                    f"(tentativa {tentativas_item}/{MAX_TENTATIVAS_INSTABILIDADE_ITEM - 1}): {exc}"
                                )
                                _notificar(
                                    status_cb,
                                    f"[{idx}/{total}] {cnpj_fmt}: instabilidade no portal eSocial. "
                                    f"Recarregando página para nova tentativa ({tentativas_item}/{MAX_TENTATIVAS_INSTABILIDADE_ITEM - 1})...",
                                )
                                cancelar_event.wait(ESPERA_RECUPERACAO_PORTAL_S)
                                verificar_govbr_indisponivel(page)
                                continue

                        tentativas_item = 0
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
                        if _verificar_ciclo_navegador():
                            break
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


def _chave_dedup_item_consulta(item: dict[str, Any]) -> tuple[str, str]:
    """Gera chave única por CNPJ + número do pedido (ou período/horário) para evitar consultas duplicadas."""
    cnpj = str(item.get("cnpj_digitos") or "").strip()
    num = str(item.get("numero_solicitacao") or "").strip()
    if num:
        return (cnpj, f"num:{num}")
    return (
        cnpj,
        f"per:{item.get('data_inicio', '')}|{item.get('data_fim', '')}|"
        f"{item.get('hora_inicio') or ''}|{item.get('hora_fim') or ''}",
    )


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
    """Wrapper para consulta de um único lote, delegando para `executar_consulta_lotes_downloads`."""
    return executar_consulta_lotes_downloads(
        lote_ids=[lote_id],
        pasta_destino=pasta_destino,
        repo=repo,
        cancelar_event=cancelar_event,
        apenas_pendentes=apenas_pendentes,
        status_cb=status_cb,
        progresso_cb=progresso_cb,
        ao_iniciar_login=ao_iniciar_login,
        ao_finalizar_login=ao_finalizar_login,
    )


def executar_consulta_lotes_downloads(
    lote_ids: list[int],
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
    Autentica com o certificado dos lotes selecionados, consulta cada CNPJ na aba
    Download -> Consulta sem duplicar itens repetidos entre lotes, baixa os pedidos
    'Disponível para Baixar' organizados por empresa e atualiza o SQLite em todos os lotes.
    """
    ids_unicos = list(dict.fromkeys(int(lid) for lid in lote_ids))
    if not ids_unicos:
        raise ValueError("Selecione ao menos um lote para consulta.")

    repo.expirar_lotes_antigos(DIAS_EXPIRACAO_LOTE)
    lotes_por_id = {l["id"]: l for l in repo.listar_lotes_resumo()}

    certificado_ref = ""
    lote_com_7_dias = False
    lotes_validos_ids: list[int] = []
    itens: list[dict[str, Any]] = []
    duplicatas_por_item_id: dict[int, list[dict[str, Any]]] = defaultdict(list)
    primario_por_chave: dict[tuple[str, str], dict[str, Any]] = {}
    pulados_finais = 0
    pulados_baixados = 0
    duplicados_ignorados = 0

    finais_sem_arquivo = {s.lower() for s in ESTADOS_FINAIS_ITEM if s != "Baixado"}

    for lid in ids_unicos:
        lote = lotes_por_id.get(lid)
        if not lote:
            raise ValueError(f"Lote #{lid} não encontrado no banco.")

        try:
            dt_lote = datetime.strptime(str(lote["criado_em"])[:10], "%Y-%m-%d").date()
            dias_lote = (datetime.now().date() - dt_lote).days
        except ValueError:
            dias_lote = 0

        if dias_lote >= DIAS_EXPIRACAO_LOTE:
            raise ValueError(
                f"Lote #{lid} possui {dias_lote} dia(s) e excedeu o prazo máximo de "
                f"{DIAS_EXPIRACAO_LOTE} dias para consulta."
            )
        if dias_lote == 7:
            lote_com_7_dias = True
        if not certificado_ref:
            certificado_ref = str(lote["certificado"])
        lotes_validos_ids.append(lid)

        for item in repo.obter_itens_lote(lid):
            status_norm = str(item.get("status") or "").strip().lower()
            arq_existente = str(item.get("arquivo_baixado") or "").strip()
            if status_norm in finais_sem_arquivo:
                pulados_finais += 1
                continue
            if status_norm == "baixado" or bool(arq_existente):
                if apenas_pendentes:
                    pulados_baixados += 1
                    continue

            chave = _chave_dedup_item_consulta(item)
            if chave in primario_por_chave:
                primario_id = int(primario_por_chave[chave]["id"])
                duplicatas_por_item_id[primario_id].append(item)
                duplicados_ignorados += 1
                continue

            primario_por_chave[chave] = item
            itens.append(item)

    if not itens:
        desc_lotes = ", ".join(f"#{lid}" for lid in lotes_validos_ids)
        raise ValueError(
            f"Nenhum item elegível para consulta nos lote(s) {desc_lotes} (todos finalizados ou já baixados)."
        )

    if pulados_finais:
        _notificar(status_cb, f"Pulando {pulados_finais} item(ns) já finalizados.")
    if pulados_baixados:
        _notificar(status_cb, f"Pulando {pulados_baixados} item(ns) já baixado(s).")
    if duplicados_ignorados:
        _notificar(
            status_cb,
            f"Mesclando {duplicados_ignorados} solicitação(ões) repetida(s) entre os lotes selecionados.",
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
    tentativas_grupo = 0
    numeros_por_cnpj: dict[str, set[str]] = defaultdict(set)

    try:
        while indice_atual < total_grupos:
            if cancelar_event.is_set():
                _notificar(status_cb, "Consulta cancelada pelo usuário.")
                break

            playwright_mgr = browser = context = page = None
            reiniciar_por_govbr = False
            empresas_na_sessao = 0

            try:
                playwright_mgr, browser, context, page = _conectar_sessao_autenticada(
                    certificado_ref,
                    cancelar_event,
                    status_cb,
                    ao_iniciar_login=ao_iniciar_login,
                    ao_finalizar_login=ao_finalizar_login,
                )

                def _verificar_ciclo_consulta() -> bool:
                    nonlocal empresas_na_sessao
                    empresas_na_sessao += 1
                    if (
                        empresas_na_sessao >= EMPRESAS_POR_CICLO_CONSULTA
                        and indice_atual < total_grupos
                        and not cancelar_event.is_set()
                    ):
                        _notificar(
                            status_cb,
                            f"[SESSAO] Ciclo de {EMPRESAS_POR_CICLO_CONSULTA} empresa(s) consultada(s). "
                            "Reiniciando navegador graciosamente...",
                        )
                        return True
                    return False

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
                                ids_alvo = [int(it["id"])] + [
                                    int(dup["id"]) for dup in duplicatas_por_item_id.get(int(it["id"]), [])
                                ]
                                for alvo_id in ids_alvo:
                                    repo.atualizar_item_download(
                                        item_id=alvo_id,
                                        status="Sem registros",
                                        detalhe_status="Nenhuma solicitação retornada na tabela Consulta.",
                                    )
                                ids_atualizados_cnpj.add(int(it["id"]))
                                atualizados += 1
                        else:
                            def _ao_atualizar_item(res: dict[str, Any]) -> None:
                                nonlocal baixados_agora, atualizados
                                item_id_prim = int(res["item_id"])
                                ids_alvo = [item_id_prim] + [
                                    int(dup["id"]) for dup in duplicatas_por_item_id.get(item_id_prim, [])
                                ]
                                for alvo_id in ids_alvo:
                                    if res.get("numero_solicitacao"):
                                        repo.atualizar_item_solicitacao(
                                            item_id=alvo_id,
                                            status=res["status"],
                                            numero_solicitacao=res["numero_solicitacao"],
                                            detalhe_status=res["detalhe_status"],
                                            razao_social=razao,
                                        )
                                    repo.atualizar_item_download(
                                        item_id=alvo_id,
                                        status=res["status"],
                                        detalhe_status=res["detalhe_status"],
                                        arquivo_baixado=res.get("arquivo_baixado") or "",
                                    )
                                ids_atualizados_cnpj.add(item_id_prim)
                                atualizados += 1
                                for it_mem in itens_cnpj:
                                    if int(it_mem["id"]) == item_id_prim:
                                        it_mem["status"] = res["status"]
                                        it_mem["arquivo_baixado"] = res.get("arquivo_baixado") or ""
                                        if res.get("baixado_agora"):
                                            it_mem["_baixado_nesta_execucao"] = True
                                        if res.get("numero_solicitacao"):
                                            it_mem["numero_solicitacao"] = res["numero_solicitacao"]
                                        break
                                if res.get("baixado_agora") or (
                                    res["status"] == "Baixado"
                                    and "já baixado" not in res["detalhe_status"].lower()
                                ):
                                    baixados_agora += 1
                                    _notificar(
                                        status_cb,
                                        f"[{idx}/{total_grupos}] Baixado pedido #{res.get('numero_solicitacao') or '-'} "
                                        f"({baixados_agora} arquivo(s) baixado(s)).",
                                    )
                                elif res["status"] == "Não localizado":
                                    _notificar(
                                        status_cb,
                                        f"[{idx}/{total_grupos}] Aviso: solicitação de {cnpj_fmt} não localizada na tabela de Consulta.",
                                    )

                            def _ao_avancar_pagina(pagina: str, _linhas: int, pendentes_restantes: int) -> None:
                                _notificar(
                                    status_cb,
                                    f"[{idx}/{total_grupos}] Consulta pág. {pagina}: "
                                    f"{pendentes_restantes} item(ns) pendente(s)...",
                                )

                            kwargs_consulta: dict[str, Any] = {}
                            if not apenas_pendentes:
                                kwargs_consulta["forcar_redownload"] = True
                            consultar_e_baixar_itens_lote(
                                page=page,
                                itens_lote=itens_cnpj,
                                pasta_empresa=pasta_empresa,
                                lote_com_7_dias=lote_com_7_dias,
                                on_item_atualizado=_ao_atualizar_item,
                                progresso_pagina_cb=_ao_avancar_pagina,
                                **kwargs_consulta,
                            )
                            verificar_govbr_indisponivel(page)
                            _notificar(status_cb, f"[{idx}/{total_grupos}] {cnpj_fmt} consultado.")

                        tentativas_govbr = 0
                        tentativas_grupo = 0
                        indice_atual += 1
                        if progresso_cb:
                            progresso_cb(idx, total_grupos, f"Concluído {idx}/{total_grupos}")
                        if _verificar_ciclo_consulta():
                            break
                    except GovBrIndisponivelError:
                        raise
                    except Exception as exc:
                        verificar_govbr_indisponivel(page)
                        if (
                            _eh_erro_transitorio_portal(exc)
                            and not cancelar_event.is_set()
                            and tentativas_grupo + 1 < MAX_TENTATIVAS_INSTABILIDADE_ITEM
                        ):
                            tentativas_grupo += 1
                            logger.warning(
                                f"[{idx}/{total_grupos}] Instabilidade/timeout ao consultar {cnpj_fmt} "
                                f"(tentativa {tentativas_grupo}/{MAX_TENTATIVAS_INSTABILIDADE_ITEM - 1}): {exc}"
                            )
                            _notificar(
                                status_cb,
                                f"[{idx}/{total_grupos}] {cnpj_fmt}: instabilidade no portal eSocial. "
                                f"Recarregando página para nova tentativa ({tentativas_grupo}/{MAX_TENTATIVAS_INSTABILIDADE_ITEM - 1})...",
                            )
                            recuperar_pagina_portal(page)
                            cancelar_event.wait(ESPERA_RECUPERACAO_PORTAL_S)
                            verificar_govbr_indisponivel(page)
                            continue

                        tentativas_grupo = 0
                        for it in itens_cnpj:
                            if int(it["id"]) in ids_atualizados_cnpj:
                                continue
                            ids_alvo = [int(it["id"])] + [
                                int(dup["id"]) for dup in duplicatas_por_item_id.get(int(it["id"]), [])
                            ]
                            for alvo_id in ids_alvo:
                                repo.atualizar_item_download(
                                    item_id=alvo_id,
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
                        if _verificar_ciclo_consulta():
                            break
            except GovBrIndisponivelError as exc:
                tentativas_govbr += 1
                _, itens_parados = grupos_lista[indice_atual]
                cnpj_parado = itens_parados[0]["cnpj_formatado"]
                if tentativas_govbr >= MAX_TENTATIVAS_GOVBR:
                    for it in itens_parados:
                        if int(it["id"]) in ids_atualizados_cnpj:
                            continue
                        ids_alvo = [int(it["id"])] + [
                            int(dup["id"]) for dup in duplicatas_por_item_id.get(int(it["id"]), [])
                        ]
                        for alvo_id in ids_alvo:
                            repo.atualizar_item_download(
                                item_id=alvo_id,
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

        for lid in lotes_validos_ids:
            repo.marcar_consulta_lote(lid, pasta_destino=str(pasta_destino))
    finally:
        _finalizar_com_thread(com_ok)

    return {"baixados": baixados_agora, "atualizados": atualizados}
