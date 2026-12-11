import tempfile
import unittest
from pathlib import Path

import customtkinter as ctk

from src.repositorio_sqlite import RepositorioESocial
from src.ui_app import _criar_icone_lixeira


class TestExcluirLote(unittest.TestCase):
    def test_remover_lote_exclui_lote_e_itens_em_cascata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = RepositorioESocial(Path(tmp) / "teste.db")
            lote_id = repo.criar_lote(
                certificado="CERT_TESTE",
                itens=[
                    {
                        "cnpj": "44880091000172",
                        "razao_social": "Empresa Teste",
                        "data_inicio": "01/01/2026",
                        "data_fim": "01/01/2026",
                    }
                ],
            )
            self.assertEqual(len(repo.listar_lotes_resumo()), 1)
            self.assertEqual(len(repo.obter_itens_lote(lote_id)), 1)

            self.assertTrue(repo.remover_lote(lote_id))
            self.assertEqual(repo.listar_lotes_resumo(), [])
            self.assertEqual(repo.obter_itens_lote(lote_id), [])
            self.assertFalse(repo.remover_lote(lote_id))

    def test_criar_icone_lixeira_retorna_ctk_image(self) -> None:
        icone = _criar_icone_lixeira(16)
        self.assertIsInstance(icone, ctk.CTkImage)
