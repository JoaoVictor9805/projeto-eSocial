from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from src.download_eventos import executar_consulta_todas_solicitacoes
from src.logs_app import traduzir_erro_usuario
from src.orquestrador import (
    executar_consulta_lote_downloads,
    executar_consulta_lotes_downloads,
    executar_lote_solicitacoes,
)
from src.perfil_esocial import (
    PortalInstabilidadeError,
    recuperar_pagina_portal,
    sair_portal_esocial,
    verificar_modal_erro_portal,
)
from src.repositorio_sqlite import RepositorioESocial
from src.solicitacao_eventos import (
    PedidoExistenteNaoLocalizadoError,
    URL_SOLICITACAO_REGEX,
    _localizar_pedido_existente_consulta,
    solicitar_todos_eventos_periodo,
)


class TestRecuperacaoInstabilidadePortal(unittest.TestCase):
    def test_verificar_modal_erro_portal_detecta_ticket(self) -> None:
        page = MagicMock()
        page.is_closed.return_value = False
        page.evaluate.return_value = {
            "texto": "Oops! Não foi possível concluir essa ação. Abrimos um ticket #12345.",
            "html": '<div class="modal show">Oops!</div>',
            "origem": "modal",
        }

        with self.assertRaises(PortalInstabilidadeError):
            verificar_modal_erro_portal(page)

    def test_traduzir_erro_usuario_portal_instabilidade(self) -> None:
        msg = traduzir_erro_usuario(PortalInstabilidadeError("ticket #123"), "a consulta")
        self.assertIn("temporariamente instável ou indisponível", msg)

    def test_solicitar_usa_no_wait_after_e_levanta_instabilidade_no_timeout(self) -> None:
        page = MagicMock()
        page.url = "https://www.esocial.gov.br/portal/Download/Pedido/Solicitacao"
        page.wait_for_function.side_effect = PlaywrightTimeoutError("Timeout 45000ms exceeded")
        page.locator.return_value.inner_text.return_value = "Cadastrar Solicitação"

        with (
            patch("src.solicitacao_eventos.obter_data_limite_portal", return_value=None),
            patch("src.solicitacao_eventos.coletar_erro_visivel", return_value=""),
            patch("src.solicitacao_eventos.verificar_modal_erro_portal"),
        ):
            with self.assertRaises(PortalInstabilidadeError):
                solicitar_todos_eventos_periodo(
                    page=page,
                    data_inicio="01/07/2021",
                    data_fim="31/07/2021",
                    salvar=True,
                )

        # Garante que click foi chamado com no_wait_after=True para não travar em navigation
        chamada_click = page.locator.return_value.click.call_args
        self.assertTrue(chamada_click.kwargs.get("no_wait_after"))

    def test_consulta_usa_no_wait_after_e_levanta_instabilidade_no_timeout(self) -> None:
        page = MagicMock()
        page.wait_for_function.side_effect = PlaywrightTimeoutError("Timeout 45000ms exceeded")
        tabela = MagicMock()
        tabela.count.return_value = 0
        page.locator.return_value = tabela

        with (
            patch("src.download_eventos.coletar_erro_visivel", return_value=""),
            patch("src.download_eventos.verificar_modal_erro_portal"),
        ):
            with self.assertRaises(PortalInstabilidadeError):
                executar_consulta_todas_solicitacoes(page)

    def test_orquestrador_solicitacao_confirma_pedido_na_consulta_apos_instabilidade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = RepositorioESocial(Path(tmp) / "rec_sol.db")
            itens_cfg = [
                {
                    "cnpj": "44880091000172",
                    "razao_social": "EMPRESA TESTE",
                    "data_inicio": "01/07/2021",
                    "data_fim": "31/07/2021",
                }
            ]

            mock_page = MagicMock()
            mock_page.is_closed.return_value = False

            with (
                patch(
                    "src.orquestrador._conectar_sessao_autenticada",
                    return_value=(MagicMock(), MagicMock(), MagicMock(), mock_page),
                ),
                patch("src.orquestrador._encerrar_sessao_e_navegador"),
                patch("src.orquestrador.verificar_govbr_indisponivel"),
                patch("src.orquestrador.recuperar_pagina_portal"),
                patch(
                    "src.orquestrador.trocar_perfil_cnpj",
                    return_value={"razao_social": "EMPRESA TESTE"},
                ),
                patch("src.orquestrador.abrir_pagina_solicitacao"),
                patch(
                    "src.orquestrador.solicitar_todos_eventos_periodo",
                    side_effect=PortalInstabilidadeError("Timeout ao salvar"),
                ),
                patch(
                    "src.orquestrador._localizar_pedido_existente_consulta",
                    return_value={"numero_solicitacao": "555123", "situacao": "Solicitado"},
                ),
            ):
                lote_id = executar_lote_solicitacoes(
                    certificado="CERT",
                    itens_config=itens_cfg,
                    repo=repo,
                    cancelar_event=threading.Event(),
                )

            salvos = repo.obter_itens_lote(lote_id)
            self.assertEqual(salvos[0]["status"], "Solicitado")
            self.assertEqual(salvos[0]["numero_solicitacao"], "555123")

    def test_orquestrador_solicitacao_recarrega_e_tenta_novamente(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = RepositorioESocial(Path(tmp) / "retry_sol.db")
            itens_cfg = [
                {
                    "cnpj": "44880091000172",
                    "razao_social": "EMPRESA TESTE",
                    "data_inicio": "01/08/2021",
                    "data_fim": "31/08/2021",
                }
            ]

            mock_page = MagicMock()
            mock_page.is_closed.return_value = False

            with (
                patch("src.orquestrador.ESPERA_RECUPERACAO_PORTAL_S", 0),
                patch(
                    "src.orquestrador._conectar_sessao_autenticada",
                    return_value=(MagicMock(), MagicMock(), MagicMock(), mock_page),
                ),
                patch("src.orquestrador._encerrar_sessao_e_navegador"),
                patch("src.orquestrador.verificar_govbr_indisponivel"),
                patch("src.orquestrador.recuperar_pagina_portal") as mock_rec,
                patch(
                    "src.orquestrador.trocar_perfil_cnpj",
                    return_value={"razao_social": "EMPRESA TESTE"},
                ),
                patch("src.orquestrador.abrir_pagina_solicitacao"),
                patch("src.orquestrador.abrir_nova_solicitacao_da_consulta"),
                patch("src.orquestrador._localizar_pedido_existente_consulta", return_value=None),
                patch(
                    "src.orquestrador.solicitar_todos_eventos_periodo",
                    side_effect=[
                        PlaywrightTimeoutError("Timeout 30000ms"),
                        {"salvo": True, "numero_solicitacao": "777888", "mensagem": "Solicitação enviada."},
                    ],
                ) as mock_sol,
            ):
                lote_id = executar_lote_solicitacoes(
                    certificado="CERT",
                    itens_config=itens_cfg,
                    repo=repo,
                    cancelar_event=threading.Event(),
                )

            self.assertEqual(mock_sol.call_count, 2)
            mock_rec.assert_called_once_with(mock_page)
            salvos = repo.obter_itens_lote(lote_id)
            self.assertEqual(salvos[0]["status"], "Solicitado")
            self.assertEqual(salvos[0]["numero_solicitacao"], "777888")

    def test_orquestrador_consulta_recarrega_e_tenta_novamente(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = RepositorioESocial(Path(tmp) / "retry_cons.db")
            lote_id = repo.criar_lote(
                certificado="CERT",
                itens=[
                    {
                        "cnpj": "44880091000172",
                        "razao_social": "EMPRESA TESTE",
                        "data_inicio": "01/09/2021",
                        "data_fim": "30/09/2021",
                    }
                ],
            )
            itens = repo.obter_itens_lote(lote_id)
            repo.atualizar_item_solicitacao(itens[0]["id"], "Solicitado", "999001", "Solicitado")

            mock_page = MagicMock()
            mock_page.is_closed.return_value = False

            def _simular_download(page, itens_lote, pasta_empresa, lote_com_7_dias, on_item_atualizado, **_kwargs):
                on_item_atualizado(
                    {
                        "item_id": itens_lote[0]["id"],
                        "numero_solicitacao": "999001",
                        "status": "Disponível para Baixar",
                        "detalhe_status": "Baixado em EMPRESA",
                        "arquivo_baixado": str(Path(tmp) / "999001.zip"),
                        "baixado_agora": True,
                    }
                )
                return []

            with (
                patch("src.orquestrador.ESPERA_RECUPERACAO_PORTAL_S", 0),
                patch(
                    "src.orquestrador._conectar_sessao_autenticada",
                    return_value=(MagicMock(), MagicMock(), MagicMock(), mock_page),
                ),
                patch("src.orquestrador._encerrar_sessao_e_navegador"),
                patch("src.orquestrador.verificar_govbr_indisponivel"),
                patch("src.orquestrador.recuperar_pagina_portal") as mock_rec,
                patch(
                    "src.orquestrador.trocar_perfil_cnpj",
                    return_value={"razao_social": "EMPRESA TESTE"},
                ),
                patch("src.orquestrador.abrir_pagina_consulta"),
                patch(
                    "src.orquestrador.executar_consulta_todas_solicitacoes",
                    side_effect=[PortalInstabilidadeError("Modal ticket"), True],
                ) as mock_cons,
                patch(
                    "src.orquestrador.consultar_e_baixar_itens_lote",
                    side_effect=_simular_download,
                ),
            ):
                res = executar_consulta_lote_downloads(
                    lote_id=lote_id,
                    repo=repo,
                    pasta_destino=Path(tmp),
                    cancelar_event=threading.Event(),
                )

            self.assertEqual(mock_cons.call_count, 2)
            mock_rec.assert_called_once_with(mock_page)
            self.assertEqual(res["baixados"], 1)
            salvos = repo.obter_itens_lote(lote_id)
            self.assertEqual(salvos[0]["status"], "Disponível para Baixar")

    def test_sair_portal_esocial_faz_retry_e_recupera_apos_timeout_ou_modal(self) -> None:
        page = MagicMock()
        page.is_closed.return_value = False
        page.url = "https://www.esocial.gov.br/portal/Home/Inicial"
        page.evaluate.return_value = ""

        btn_sair = MagicMock()
        btn_sair.click.side_effect = [PlaywrightTimeoutError("Timeout 10000ms"), None]
        page.locator.return_value.first = btn_sair

        dialog = MagicMock()
        page.get_by_role.return_value.first = dialog

        with (
            patch("src.perfil_esocial.detectar_modal_erro_portal", return_value=""),
            patch("src.perfil_esocial.verificar_modal_erro_portal"),
            patch("src.perfil_esocial.recuperar_pagina_portal") as mock_rec,
        ):
            ok = sair_portal_esocial(page, timeout_ms=5000, max_tentativas=3)

        self.assertTrue(ok)
        self.assertEqual(btn_sair.click.call_count, 2)
        mock_rec.assert_called_once_with(page, timeout_ms=5000)
        chamada_confirmar = dialog.get_by_role.return_value.first.click.call_args
        self.assertTrue(chamada_confirmar.kwargs.get("no_wait_after"))

    def test_localizar_pedido_existente_consulta_via_datatables_completo(self) -> None:
        page = MagicMock()
        page.url = "https://www.esocial.gov.br/portal/Download/Pedido/Consulta"
        page.evaluate.return_value = {
            "origem": "datatables",
            "linhas": [
                {
                    "numero": "9001",
                    "tipo": "Todos os eventos entregues em um determinado período",
                    "detalhamento": "Data Inicial: 01/05/2021 Data Final: 31/05/2021",
                    "situacao": "Solicitado",
                },
                {
                    "numero": "8002",
                    "tipo": "Todos os eventos entregues em um determinado período",
                    "detalhamento": "Data Inicial: 01/01/2018 Data Final: 31/01/2018",
                    "situacao": "Disponível para Baixar",
                },
            ],
        }

        with (
            patch("src.solicitacao_eventos.executar_consulta_todas_solicitacoes", return_value=True),
            patch("src.solicitacao_eventos._avancar_proxima_pagina") as mock_next,
        ):
            res = _localizar_pedido_existente_consulta(
                page=page,
                dt_ini="01/01/2018",
                dt_fim="31/01/2018",
            )

        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["numero_solicitacao"], "8002")
        self.assertEqual(res["situacao"], "Disponível para Baixar")
        mock_next.assert_not_called()

    def test_orquestrador_notifica_solicitacao_nao_encontrada(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = RepositorioESocial(Path(tmp) / "nao_loc.db")
            itens_cfg = [
                {
                    "cnpj": "44880091000172",
                    "razao_social": "EMPRESA TESTE",
                    "data_inicio": "01/01/2018",
                    "data_fim": "31/01/2018",
                }
            ]
            mensagens: list[str] = []
            mock_page = MagicMock()
            mock_page.is_closed.return_value = False

            with (
                patch(
                    "src.orquestrador._conectar_sessao_autenticada",
                    return_value=(MagicMock(), MagicMock(), MagicMock(), mock_page),
                ),
                patch("src.orquestrador._encerrar_sessao_e_navegador"),
                patch("src.orquestrador.verificar_govbr_indisponivel"),
                patch(
                    "src.orquestrador.trocar_perfil_cnpj",
                    return_value={"razao_social": "EMPRESA TESTE"},
                ),
                patch("src.orquestrador.abrir_pagina_solicitacao"),
                patch(
                    "src.orquestrador.solicitar_todos_eventos_periodo",
                    side_effect=PedidoExistenteNaoLocalizadoError("Solicitação não encontrada na tela de Consulta."),
                ),
            ):
                lote_id = executar_lote_solicitacoes(
                    certificado="CERT",
                    itens_config=itens_cfg,
                    repo=repo,
                    cancelar_event=threading.Event(),
                    status_cb=mensagens.append,
                )

            salvos = repo.obter_itens_lote(lote_id)
            self.assertEqual(salvos[0]["status"], "Não localizado")
            self.assertTrue(any("solicitação não encontrada" in m.lower() for m in mensagens))

    def test_recuperar_pagina_portal_clica_fechar_e_sai_da_url_de_erro(self) -> None:
        page = MagicMock()
        page.is_closed.return_value = False
        page.url = "https://www.esocial.gov.br/portal/Erro/Detalhe/DetalharErro?ticket=123"

        btn_fechar = MagicMock()
        btn_fechar.count.return_value = 1
        btn_fechar.is_visible.return_value = True
        page.locator.return_value.first = btn_fechar

        with patch("src.perfil_esocial.detectar_modal_erro_portal", return_value=""):
            recuperar_pagina_portal(page, timeout_ms=5000)

        btn_fechar.click.assert_called_once()
        page.goto.assert_called_once_with(
            "https://www.esocial.gov.br/portal/Home/Inicial",
            wait_until="domcontentloaded",
            timeout=5000,
        )
        page.reload.assert_not_called()

    def test_url_solicitacao_regex_casa_com_download_maiusculo(self) -> None:
        self.assertIsNotNone(
            URL_SOLICITACAO_REGEX.match("https://www.esocial.gov.br/portal/Download/Pedido/Solicitacao")
        )
        self.assertIsNotNone(
            URL_SOLICITACAO_REGEX.match("https://www.esocial.gov.br/portal/download/Pedido/Solicitacao")
        )

    def test_solicitacao_reinicia_navegador_a_cada_ciclo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = RepositorioESocial(Path(tmp) / "ciclo.db")
            itens_cfg = [
                {"cnpj": "44880091000172", "data_inicio": "01/01/2021", "data_fim": "31/01/2021"},
                {"cnpj": "44880091000172", "data_inicio": "01/02/2021", "data_fim": "28/02/2021"},
                {"cnpj": "44880091000172", "data_inicio": "01/03/2021", "data_fim": "31/03/2021"},
            ]
            mock_page = MagicMock()
            mock_page.is_closed.return_value = False

            with (
                patch("src.orquestrador.SOLICITACOES_POR_CICLO_NAVEGADOR", 2),
                patch(
                    "src.orquestrador._conectar_sessao_autenticada",
                    return_value=(MagicMock(), MagicMock(), MagicMock(), mock_page),
                ) as mock_con,
                patch("src.orquestrador._encerrar_sessao_e_navegador") as mock_enc,
                patch("src.orquestrador.verificar_govbr_indisponivel"),
                patch(
                    "src.orquestrador.trocar_perfil_cnpj",
                    return_value={"razao_social": "EMPRESA TESTE"},
                ),
                patch("src.orquestrador.abrir_pagina_solicitacao"),
                patch("src.orquestrador.abrir_nova_solicitacao_da_consulta"),
                patch(
                    "src.orquestrador.solicitar_todos_eventos_periodo",
                    side_effect=[
                        {"salvo": True, "numero_solicitacao": "101", "mensagem": "OK"},
                        {"salvo": True, "numero_solicitacao": "102", "mensagem": "OK"},
                        {"salvo": True, "numero_solicitacao": "103", "mensagem": "OK"},
                    ],
                ),
            ):
                lote_id = executar_lote_solicitacoes(
                    certificado="CERT",
                    itens_config=itens_cfg,
                    repo=repo,
                    cancelar_event=threading.Event(),
                )

            self.assertEqual(mock_con.call_count, 2)
            self.assertEqual(mock_enc.call_count, 2)
            salvos = repo.obter_itens_lote(lote_id)
            self.assertEqual([s["status"] for s in salvos], ["Solicitado", "Solicitado", "Solicitado"])

    def test_consulta_multiplos_lotes_sem_duplicar_repetidos(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = RepositorioESocial(Path(tmp) / "multi_lotes.db")
            lote1 = repo.criar_lote(
                certificado="CERT",
                itens=[
                    {"cnpj": "44880091000172", "data_inicio": "01/07/2021", "data_fim": "31/07/2021"},
                ],
            )
            lote2 = repo.criar_lote(
                certificado="CERT",
                itens=[
                    {"cnpj": "44880091000172", "data_inicio": "01/07/2021", "data_fim": "31/07/2021"},
                    {"cnpj": "44880091000172", "data_inicio": "01/08/2021", "data_fim": "31/08/2021"},
                ],
            )
            it1 = repo.obter_itens_lote(lote1)
            it2 = repo.obter_itens_lote(lote2)
            repo.atualizar_item_solicitacao(it1[0]["id"], "Solicitado", "7001", "OK")
            repo.atualizar_item_solicitacao(it2[0]["id"], "Solicitado", "7001", "OK")
            repo.atualizar_item_solicitacao(it2[1]["id"], "Solicitado", "7002", "OK")

            mock_page = MagicMock()
            mock_page.is_closed.return_value = False
            itens_enviados_consulta: list[int] = []

            def _simular_download(page, itens_lote, pasta_empresa, lote_com_7_dias, on_item_atualizado, **_kwargs):
                itens_enviados_consulta.append(len(itens_lote))
                for it in itens_lote:
                    on_item_atualizado(
                        {
                            "item_id": it["id"],
                            "numero_solicitacao": it["numero_solicitacao"],
                            "status": "Disponível para Baixar",
                            "detalhe_status": "Baixado em EMPRESA",
                            "arquivo_baixado": str(Path(tmp) / f"{it['numero_solicitacao']}.zip"),
                            "baixado_agora": True,
                        }
                    )
                return []

            with (
                patch(
                    "src.orquestrador._conectar_sessao_autenticada",
                    return_value=(MagicMock(), MagicMock(), MagicMock(), mock_page),
                ),
                patch("src.orquestrador._encerrar_sessao_e_navegador"),
                patch("src.orquestrador.verificar_govbr_indisponivel"),
                patch(
                    "src.orquestrador.trocar_perfil_cnpj",
                    return_value={"razao_social": "EMPRESA TESTE"},
                ),
                patch("src.orquestrador.abrir_pagina_consulta"),
                patch("src.orquestrador.executar_consulta_todas_solicitacoes", return_value=True),
                patch("src.orquestrador.consultar_e_baixar_itens_lote", side_effect=_simular_download),
            ):
                res = executar_consulta_lotes_downloads(
                    lote_ids=[lote1, lote2],
                    pasta_destino=Path(tmp),
                    repo=repo,
                    cancelar_event=threading.Event(),
                )

            # 3 itens nos 2 lotes, mas 7001 repetido -> apenas 2 consultados/baixados
            self.assertEqual(itens_enviados_consulta, [2])
            self.assertEqual(res["baixados"], 2)
            # Ambos os lotes devem refletir o download de 7001
            self.assertEqual(repo.obter_itens_lote(lote1)[0]["status"], "Disponível para Baixar")
            self.assertEqual(repo.obter_itens_lote(lote2)[0]["status"], "Disponível para Baixar")
            self.assertEqual(repo.obter_itens_lote(lote2)[1]["status"], "Disponível para Baixar")

    def test_consulta_reinicia_navegador_a_cada_3_empresas_e_nao_para_mesma_empresa(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = RepositorioESocial(Path(tmp) / "ciclo_cons.db")
            lote_5_emp = repo.criar_lote(
                certificado="CERT",
                itens=[
                    {"cnpj": "11222333000181", "data_inicio": "01/01/2021", "data_fim": "31/01/2021"},
                    {"cnpj": "00000000000191", "data_inicio": "01/01/2021", "data_fim": "31/01/2021"},
                    {"cnpj": "11444777000161", "data_inicio": "01/01/2021", "data_fim": "31/01/2021"},
                    {"cnpj": "44880091000172", "data_inicio": "01/01/2021", "data_fim": "31/01/2021"},
                    {"cnpj": "27946340000166", "data_inicio": "01/01/2021", "data_fim": "31/01/2021"},
                ],
            )
            lote_1_emp = repo.criar_lote(
                certificado="CERT",
                itens=[
                    {"cnpj": "44880091000172", "data_inicio": "01/02/2021", "data_fim": "28/02/2021"},
                    {"cnpj": "44880091000172", "data_inicio": "01/03/2021", "data_fim": "31/03/2021"},
                    {"cnpj": "44880091000172", "data_inicio": "01/04/2021", "data_fim": "30/04/2021"},
                    {"cnpj": "44880091000172", "data_inicio": "01/05/2021", "data_fim": "31/05/2021"},
                ],
            )

            mock_page = MagicMock()
            mock_page.is_closed.return_value = False

            with (
                patch(
                    "src.orquestrador._conectar_sessao_autenticada",
                    return_value=(MagicMock(), MagicMock(), MagicMock(), mock_page),
                ) as mock_con,
                patch("src.orquestrador._encerrar_sessao_e_navegador") as mock_enc,
                patch("src.orquestrador.verificar_govbr_indisponivel"),
                patch(
                    "src.orquestrador.trocar_perfil_cnpj",
                    return_value={"razao_social": "EMPRESA TESTE"},
                ),
                patch("src.orquestrador.abrir_pagina_consulta"),
                patch("src.orquestrador.executar_consulta_todas_solicitacoes", return_value=False),
                patch("src.orquestrador.EMPRESAS_POR_CICLO_CONSULTA", 3),
            ):
                executar_consulta_lotes_downloads(
                    lote_ids=[lote_5_emp],
                    pasta_destino=Path(tmp),
                    repo=repo,
                    cancelar_event=threading.Event(),
                )
                self.assertEqual(mock_con.call_count, 2)
                self.assertEqual(mock_enc.call_count, 2)

                mock_con.reset_mock()
                mock_enc.reset_mock()

                executar_consulta_lotes_downloads(
                    lote_ids=[lote_1_emp],
                    pasta_destino=Path(tmp),
                    repo=repo,
                    cancelar_event=threading.Event(),
                )
                self.assertEqual(mock_con.call_count, 1)
                self.assertEqual(mock_enc.call_count, 1)


if __name__ == "__main__":
    unittest.main()
