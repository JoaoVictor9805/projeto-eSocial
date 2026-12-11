from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from src.orquestrador import executar_lote_solicitacoes
from src.repositorio_sqlite import RepositorioESocial
from src.solicitacao_eventos import (
    _localizar_pedido_existente_consulta,
    abrir_nova_solicitacao_da_consulta,
    solicitar_todos_eventos_periodo,
)


class TestFluxoSolicitacaoStatus(unittest.TestCase):
    def test_estimativa_24h_e_resumo_tag_baixado(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.db"
            repo = RepositorioESocial(db_path)

            lote_id = repo.criar_lote(
                certificado="CERT TESTE",
                itens=[
                    {
                        "cnpj": "27946340000166",
                        "razao_social": "EMPRESA A",
                        "data_inicio": "01/11/2026",
                        "data_fim": "30/11/2026",
                    },
                    {
                        "cnpj": "27946340000166",
                        "razao_social": "EMPRESA A",
                        "data_inicio": "01/12/2026",
                        "data_fim": "05/12/2026",
                    },
                    {
                        "cnpj": "11222333000181",
                        "razao_social": "EMPRESA B",
                        "data_inicio": "01/12/2026",
                        "data_fim": "05/12/2026",
                    },
                ],
            )
            itens = repo.obter_itens_lote(lote_id)

            repo.atualizar_item_solicitacao(itens[0]["id"], status="Solicitado", numero_solicitacao="1001")
            repo.atualizar_item_solicitacao(itens[1]["id"], status="Solicitado", numero_solicitacao="1002")
            repo.atualizar_item_download(
                itens[2]["id"],
                status="Disponível para Baixar",
                detalhe_status="Baixado em downloads",
                arquivo_baixado=str(Path(tmp) / "arquivo.zip"),
            )

            # Retroage o item 0 para 25h atrás
            antigo = (datetime.now() - timedelta(hours=25)).strftime("%Y-%m-%d %H:%M:%S")
            with repo._conectar() as conn:
                conn.execute("UPDATE lote_itens SET atualizado_em = ? WHERE id = ?", (antigo, itens[0]["id"]))

            atualizados = repo.atualizar_estimativa_disponibilidade(horas=24)
            self.assertEqual(atualizados, 1)

            itens_pos = repo.obter_itens_lote(lote_id)
            self.assertEqual(itens_pos[0]["status"], "Disponível (estimativa)")
            self.assertEqual(itens_pos[1]["status"], "Solicitado")
            self.assertEqual(itens_pos[2]["status"], "Disponível para Baixar")

            resumo = repo.listar_lotes_resumo()[0]
            self.assertEqual(resumo["total_baixados"], 1)
            self.assertEqual(resumo["total_pendentes"], 2)
            self.assertEqual(resumo["total_consultaveis"], 2)

    def test_atalho_nova_solicitacao_na_consulta(self) -> None:
        page = MagicMock()
        page.url = "https://www.esocial.gov.br/portal/Download/Pedido/Consulta"
        btn = MagicMock()
        btn.count.return_value = 1
        btn.is_visible.return_value = True
        page.locator.return_value.first = btn

        abrir_nova_solicitacao_da_consulta(page)

        btn.click.assert_called_once()
        page.wait_for_url.assert_called_once()

    def test_atalho_nova_solicitacao_nao_falha_se_url_ja_navegou_no_timeout(self) -> None:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        page = MagicMock()
        page.url = "https://www.esocial.gov.br/portal/Download/Pedido/Consulta"
        btn = MagicMock()
        btn.count.return_value = 1
        btn.is_visible.return_value = True
        page.locator.return_value.first = btn

        def _simular_click() -> None:
            page.url = "https://www.esocial.gov.br/portal/download/Pedido/Solicitacao"

        btn.click.side_effect = _simular_click
        page.wait_for_url.side_effect = PlaywrightTimeoutError("Timeout 20000ms exceeded")

        abrir_nova_solicitacao_da_consulta(page)

        btn.click.assert_called_once()
        page.wait_for_url.assert_called_once()
        page.locator.return_value.wait_for.assert_called_once()

    def test_localizar_pedido_existente_consulta_paginado(self) -> None:
        page = MagicMock()
        page.url = "https://www.esocial.gov.br/portal/Download/Pedido/Consulta"
        page.evaluate.side_effect = [
            [
                {
                    "numero": "42930001",
                    "tipo": "Todos os eventos entregues em um determinado período",
                    "detalhamento": "Data Inicial: 01/10/2026 Data Final: 31/10/2026",
                    "situacao": "Finalizado",
                }
            ],
            [
                {
                    "numero": "42936894",
                    "tipo": "Todos os eventos entregues em um determinado período",
                    "detalhamento": "Data Inicial: 01/12/2024 Data Final: 01/12/2024 Hora Inicial: 00:00 Hora Final: 23:00",
                    "situacao": "Disponível para Baixar",
                }
            ],
        ]

        with (
            patch("src.solicitacao_eventos.executar_consulta_todas_solicitacoes", return_value=True),
            patch("src.solicitacao_eventos._avancar_proxima_pagina", side_effect=[True, False]),
        ):
            res = _localizar_pedido_existente_consulta(
                page=page,
                dt_ini="01/12/2024",
                dt_fim="01/12/2024",
                hora_ini="00:00",
                hora_fim="23:00",
            )

        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["numero_solicitacao"], "42936894")
        self.assertEqual(res["situacao"], "Disponível para Baixar")

    def test_solicitar_trata_ja_existe_pedido_do_mesmo_tipo(self) -> None:
        page = MagicMock()
        page.url = "https://www.esocial.gov.br/portal/Download/Pedido/Solicitacao"

        with (
            patch("src.solicitacao_eventos.obter_data_limite_portal", return_value=None),
            patch(
                "src.solicitacao_eventos.coletar_erro_visivel",
                return_value="Pedido não foi aceito. Já existe um pedido do mesmo tipo.",
            ),
            patch(
                "src.solicitacao_eventos._localizar_pedido_existente_consulta",
                return_value={"numero_solicitacao": "42939999", "situacao": "Disponível para Baixar"},
            ),
        ):
            res = solicitar_todos_eventos_periodo(
                page=page,
                data_inicio="01/12/2024",
                data_fim="31/12/2024",
                salvar=True,
            )

        self.assertTrue(res["salvo"])
        self.assertTrue(res["pedido_existente"])
        self.assertEqual(res["numero_solicitacao"], "42939999")
        self.assertEqual(res["situacao_portal"], "Disponível para Baixar")

    def test_orquestrador_reutiliza_perfil_para_mesmo_cnpj_e_grava_status_existente(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = RepositorioESocial(Path(tmp) / "orq.db")
            itens_cfg = [
                {
                    "cnpj": "27946340000166",
                    "razao_social": "EMP A",
                    "data_inicio": "01/11/2026",
                    "data_fim": "30/11/2026",
                },
                {
                    "cnpj": "27946340000166",
                    "razao_social": "EMP A",
                    "data_inicio": "01/12/2026",
                    "data_fim": "05/12/2026",
                },
                {
                    "cnpj": "11222333000181",
                    "razao_social": "EMP B",
                    "data_inicio": "01/12/2026",
                    "data_fim": "05/12/2026",
                },
            ]

            mock_pw = MagicMock()
            mock_browser = MagicMock()
            mock_context = MagicMock()
            mock_page = MagicMock()
            mock_page.is_closed.return_value = False

            with (
                patch(
                    "src.orquestrador._conectar_sessao_autenticada",
                    return_value=(mock_pw, mock_browser, mock_context, mock_page),
                ),
                patch("src.orquestrador._encerrar_sessao_e_navegador"),
                patch("src.orquestrador.verificar_govbr_indisponivel"),
                patch(
                    "src.orquestrador.trocar_perfil_cnpj",
                    return_value={"razao_social": "EMPRESA TESTE"},
                ) as mock_trocar,
                patch("src.orquestrador.abrir_pagina_solicitacao") as mock_abrir_sol,
                patch("src.orquestrador.abrir_nova_solicitacao_da_consulta") as mock_nova_sol,
                patch(
                    "src.orquestrador.solicitar_todos_eventos_periodo",
                    side_effect=[
                        {"salvo": True, "numero_solicitacao": "101", "mensagem": "Solicitação enviada."},
                        {
                            "salvo": True,
                            "pedido_existente": True,
                            "numero_solicitacao": "99",
                            "situacao_portal": "Disponível para Baixar",
                            "mensagem": "Pedido já existente localizado na consulta.",
                        },
                        {"salvo": True, "numero_solicitacao": "102", "mensagem": "Solicitação enviada."},
                    ],
                ),
            ):
                lote_id = executar_lote_solicitacoes(
                    certificado="CERT",
                    itens_config=itens_cfg,
                    repo=repo,
                    cancelar_event=threading.Event(),
                )

            self.assertEqual(mock_trocar.call_count, 2)
            self.assertEqual(mock_abrir_sol.call_count, 2)
            self.assertEqual(mock_nova_sol.call_count, 1)

            itens_salvos = repo.obter_itens_lote(lote_id)
            self.assertEqual(itens_salvos[0]["status"], "Solicitado")
            self.assertEqual(itens_salvos[1]["status"], "Disponível para Baixar")
            self.assertEqual(itens_salvos[1]["numero_solicitacao"], "99")
            self.assertEqual(itens_salvos[2]["status"], "Solicitado")

    def test_limpar_lotes_antigos_30_dias_cascade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = RepositorioESocial(Path(tmp) / "limpeza.db")
            lote_antigo = repo.criar_lote(
                certificado="CERT",
                itens=[{"cnpj": "27946340000166", "data_inicio": "01/10/2026", "data_fim": "31/10/2026"}],
            )
            lote_recente = repo.criar_lote(
                certificado="CERT",
                itens=[{"cnpj": "27946340000166", "data_inicio": "01/12/2026", "data_fim": "10/12/2026"}],
            )

            data_antiga = (datetime.now() - timedelta(days=31)).strftime("%Y-%m-%d %H:%M:%S")
            with repo._conectar() as conn:
                conn.execute("UPDATE lotes SET criado_em = ? WHERE id = ?", (data_antiga, lote_antigo))

            removidos = repo.limpar_lotes_antigos(30)
            self.assertEqual(removidos, 1)
            self.assertEqual(repo.obter_itens_lote(lote_antigo), [])
            self.assertEqual(len(repo.obter_itens_lote(lote_recente)), 1)
            self.assertEqual([l["id"] for l in repo.listar_lotes_resumo()], [lote_recente])

    def test_contar_pedidos_hoje_ignora_existentes_e_erros(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = RepositorioESocial(Path(tmp) / "contagem.db")
            cnpj = "44880091000172"
            lote_id = repo.criar_lote(
                certificado="CERT",
                itens=[
                    {"cnpj": cnpj, "data_inicio": "01/01/2018", "data_fim": "31/01/2018"},
                    {"cnpj": cnpj, "data_inicio": "01/02/2018", "data_fim": "28/02/2018"},
                    {"cnpj": cnpj, "data_inicio": "01/03/2018", "data_fim": "31/03/2018"},
                    {"cnpj": cnpj, "data_inicio": "01/04/2018", "data_fim": "30/04/2018"},
                    {"cnpj": cnpj, "data_inicio": "01/05/2018", "data_fim": "31/05/2018"},
                    {"cnpj": cnpj, "data_inicio": "01/06/2018", "data_fim": "30/06/2018"},
                    {"cnpj": cnpj, "data_inicio": "01/07/2018", "data_fim": "31/07/2018"},
                ],
            )
            itens = repo.obter_itens_lote(lote_id)
            repo.atualizar_item_solicitacao(itens[0]["id"], "Solicitado", "101", "Solicitação enviada com sucesso.")
            repo.atualizar_item_solicitacao(
                itens[1]["id"],
                "Solicitado",
                "101",
                "Pedido já existente localizado na consulta.",
                pedido_existente=True,
            )
            # Mesmo após download sobrescrever detalhe_status, pedido_existente=1 continua excluído
            repo.atualizar_item_download(itens[1]["id"], "Baixado", "Baixado em arquivo.zip", "arquivo.zip")
            repo.atualizar_item_solicitacao(itens[2]["id"], "Erro na solicitação", "", "Timeout")
            repo.atualizar_item_solicitacao(itens[3]["id"], "Data inválida", "", "Excede limite")
            repo.atualizar_item_solicitacao(itens[4]["id"], "Cancelado", "", "Cancelado")
            repo.atualizar_item_solicitacao(itens[5]["id"], "Não localizado", "", "Já existe mas não localizado")
            # itens[6] permanece 'Pendente' (não enviado)

            contagem = repo.contar_pedidos_hoje_por_cnpj([cnpj])
            self.assertEqual(contagem[cnpj], 1)


if __name__ == "__main__":
    unittest.main()
