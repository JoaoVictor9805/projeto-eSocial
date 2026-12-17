from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from src.download_eventos import _linha_corresponde_item, consultar_e_baixar_itens_lote
from src.repositorio_sqlite import RepositorioESocial
from src.ui_app import _dividir_periodo_por_mes


class TestLoteManualConsulta(unittest.TestCase):
    def test_linha_corresponde_item_com_intervalo_data_solicitacao(self) -> None:
        linha_dez_08 = {
            "numero": "5002",
            "detalhamento": "Data Inicial: 01/01/2026 Data Final: 31/01/2026",
            "data_hora": "08/12/2026 14:20:00",
        }
        linha_set_07 = {
            "numero": "4001",
            "detalhamento": "Data Inicial: 01/01/2026 Data Final: 31/01/2026",
            "data_hora": "07/09/2026 09:10:00",
        }

        item_intervalo = {
            "data_inicio": "01/01/2026",
            "data_fim": "31/01/2026",
            "data_solicitacao": "07/12/2026",
            "data_solicitacao_fim": "09/12/2026",
        }
        self.assertTrue(_linha_corresponde_item(linha_dez_08, item_intervalo))
        self.assertFalse(_linha_corresponde_item(linha_set_07, item_intervalo))

        item_so_inicio = {
            "data_inicio": "01/01/2026",
            "data_fim": "31/01/2026",
            "data_solicitacao": "01/12/2026",
            "data_solicitacao_fim": "",
        }
        self.assertTrue(_linha_corresponde_item(linha_dez_08, item_so_inicio))
        self.assertFalse(_linha_corresponde_item(linha_set_07, item_so_inicio))

        item_sem_data = {
            "data_inicio": "01/01/2026",
            "data_fim": "31/01/2026",
            "data_solicitacao": "",
            "data_solicitacao_fim": "",
        }
        self.assertTrue(_linha_corresponde_item(linha_dez_08, item_sem_data))
        self.assertTrue(_linha_corresponde_item(linha_set_07, item_sem_data))

    def test_dividir_periodo_longo_em_meses_para_lote_manual(self) -> None:
        subs = _dividir_periodo_por_mes({
            "data_inicio": "01/01/2018",
            "data_fim": "31/12/2026",
            "hora_inicio": None,
            "hora_fim": None,
        })
        self.assertEqual(len(subs), 108)
        self.assertEqual(subs[0]["data_inicio"], "01/01/2018")
        self.assertEqual(subs[0]["data_fim"], "31/01/2018")
        self.assertEqual(subs[-1]["data_inicio"], "01/12/2026")
        self.assertEqual(subs[-1]["data_fim"], "31/12/2026")

    def test_lote_manual_nao_conta_no_limite_diario_e_grava_intervalo_solicitacao(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = RepositorioESocial(Path(tmp) / "manual.db")
            lote_id = repo.criar_lote(
                certificado="CERT",
                itens=[
                    {
                        "cnpj": "27946340000166",
                        "razao_social": "EMPRESA A",
                        "data_inicio": "01/01/2026",
                        "data_fim": "31/01/2026",
                        "data_solicitacao": "07/12/2026",
                        "data_solicitacao_fim": "09/12/2026",
                        "status": "Solicitado",
                        "detalhe_status": "Lote manual cadastrado para consulta.",
                        "pedido_existente": 1,
                    }
                ],
            )
            itens = repo.obter_itens_lote(lote_id)
            self.assertEqual(len(itens), 1)
            self.assertEqual(itens[0]["status"], "Solicitado")
            self.assertEqual(itens[0]["data_solicitacao"], "07/12/2026")
            self.assertEqual(itens[0]["data_solicitacao_fim"], "09/12/2026")
            self.assertEqual(repo.contar_pedidos_hoje_por_cnpj(["27946340000166"])["27946340000166"], 0)

    def test_consulta_trata_finalizado_e_nao_localizado(self) -> None:
        page = MagicMock()
        page.evaluate.return_value = [
            {
                "numero": "42276009",
                "solicitante": "27.946.340/0001-66",
                "tipo": "Todos os eventos entregues em um determinado período",
                "detalhamento": "Data Inicial: 01/05/2026 Data Final: 31/05/2026",
                "situacao": "Finalizado",
                "data_hora": "19/11/2026 11:13:34",
                "href_download": "",
            }
        ]

        itens_lote = [
            {
                "id": 1,
                "data_inicio": "01/05/2026",
                "data_fim": "31/05/2026",
                "status": "Solicitado",
            },
            {
                "id": 2,
                "data_inicio": "01/08/2026",
                "data_fim": "31/08/2026",
                "status": "Solicitado",
            },
        ]

        with (
            patch("src.download_eventos._obter_numero_pagina_atual", return_value="1"),
            patch("src.download_eventos._avancar_proxima_pagina", return_value=False),
            patch("src.download_eventos.verificar_modal_erro_portal"),
        ):
            resultados = consultar_e_baixar_itens_lote(
                page=page,
                itens_lote=itens_lote,
                pasta_empresa="downloads/teste",
            )

        por_id = {r["item_id"]: r for r in resultados}
        self.assertEqual(por_id[1]["status"], "Indisponível")
        self.assertEqual(por_id[2]["status"], "Não localizado")


if __name__ == "__main__":
    unittest.main()
