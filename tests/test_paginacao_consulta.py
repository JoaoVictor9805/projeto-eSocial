import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.download_eventos import (
    MAX_PAGINAS_CONSULTA,
    _avancar_proxima_pagina,
    consultar_e_baixar_itens_lote,
)
from src.login_govbr import DELAY_SLOW_MO_MS
from src.perfil_esocial import PortalInstabilidadeError


class _FakeLocator:
    def __init__(
        self,
        *,
        visible: bool = True,
        classes: str = "paginate_button next",
        text: str = "",
        on_click=None,
        on_eval=None,
    ) -> None:
        self._visible = visible
        self._classes = classes
        self._text = text
        self._on_click = on_click
        self._on_eval = on_eval

    @property
    def first(self):
        return self

    def count(self) -> int:
        return 1 if self._visible is not None else 0

    def is_visible(self) -> bool:
        return bool(self._visible)

    def get_attribute(self, name: str) -> str | None:
        if name == "class":
            return self._classes
        return None

    def inner_text(self) -> str:
        return self._text

    def scroll_into_view_if_needed(self, timeout: int = 3000) -> None:
        return None

    def click(self, timeout: int = 5000) -> None:
        if self._on_click:
            self._on_click()

    def evaluate(self, script: str):
        if self._on_eval:
            return self._on_eval(script)
        return None


class _FakePagePaginacao:
    def __init__(self, *, next_visible: bool = True, next_disabled: bool = False, fail_next_click: bool = False) -> None:
        self.pagina = 1
        self.total_paginas = 2
        self.next_visible = next_visible
        self.next_disabled = next_disabled
        self.fail_next_click = fail_next_click
        self.trocou = False

    def locator(self, selector: str, has_text=None):
        if selector == "#DataTables_Table_0_next":
            classes = "paginate_button next disabled" if self.next_disabled else "paginate_button next"
            def _click_next():
                if self.fail_next_click:
                    raise RuntimeError("Intercepted click")
                self.pagina = 2
                self.trocou = True

            return _FakeLocator(
                visible=self.next_visible,
                classes=classes,
                on_click=_click_next,
                on_eval=lambda _: self._avancar_via_estado(),
            )
        if selector == "#DataTables_Table_0_paginate a.paginate_button.current":
            return _FakeLocator(visible=True, text=str(self.pagina))
        if selector == "#DataTables_Table_0_paginate a.paginate_button":
            def _click_num():
                self.pagina = 2
                self.trocou = True

            return _FakeLocator(visible=True, text="2", on_click=_click_num)
        if selector == "#DataTables_Table_0 tbody tr td":
            return _FakeLocator(visible=True, text=f"REQ_{self.pagina}")
        return _FakeLocator(visible=False)

    def _avancar_via_estado(self) -> bool:
        self.pagina = 2
        self.trocou = True
        return True

    def evaluate(self, script: str):
        if "dataTable" in script and "draw" in script:
            return self._avancar_via_estado()
        if "dataTable" in script and "info.page + 1" in script:
            return self.pagina < self.total_paginas
        if "document.querySelectorAll('#DataTables_Table_0 tbody tr')" in script:
            if self.pagina == 1:
                return [
                    {
                        "numero": "1001",
                        "detalhamento": "Data Inicial: 01/01/2026 Data Final: 01/01/2026",
                        "situacao": "Disponível para Baixar",
                        "href_download": "/dl/1001",
                    }
                ]
            return [
                {
                    "numero": "1002",
                    "detalhamento": "Data Inicial: 02/01/2026 Data Final: 02/01/2026",
                    "situacao": "Disponível para Baixar",
                    "href_download": "/dl/1002",
                }
            ]
        return None

    def wait_for_function(self, script: str, arg=None, timeout: int = 5000) -> None:
        if not self.trocou:
            from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
            raise PlaywrightTimeoutError("Timeout")


class TestPaginacaoConsulta(unittest.TestCase):
    def test_avancar_proxima_pagina_faz_fallback_para_botao_numerico_quando_next_falha(self) -> None:
        page = _FakePagePaginacao(next_visible=True, fail_next_click=True)
        with patch("src.download_eventos.verificar_modal_erro_portal"):
            self.assertTrue(_avancar_proxima_pagina(page))
        self.assertEqual(page.pagina, 2)

    def test_avancar_proxima_pagina_faz_fallback_para_api_datatables_quando_next_invisivel(self) -> None:
        page = _FakePagePaginacao(next_visible=False)
        with patch("src.download_eventos.verificar_modal_erro_portal"):
            self.assertTrue(_avancar_proxima_pagina(page))
        self.assertEqual(page.pagina, 2)

    def test_avancar_proxima_pagina_retorna_false_quando_disabled(self) -> None:
        page = _FakePagePaginacao(next_visible=True, next_disabled=True)
        self.assertFalse(_avancar_proxima_pagina(page))

    def test_consultar_e_baixar_itens_lote_percorre_segunda_pagina(self) -> None:
        page = _FakePagePaginacao(next_visible=True, fail_next_click=True)
        with tempfile.TemporaryDirectory() as tmp:
            itens = [
                {"id": 1, "numero_solicitacao": "1001", "data_inicio": "01/01/2026", "data_fim": "01/01/2026"},
                {"id": 2, "numero_solicitacao": "1002", "data_inicio": "02/01/2026", "data_fim": "02/01/2026"},
            ]
            with (
                patch("src.download_eventos.verificar_modal_erro_portal"),
                patch(
                    "src.download_eventos._baixar_com_retentativa",
                    side_effect=lambda page, numero_solicitacao, pasta_destino, timeout_ms: Path(pasta_destino) / f"{numero_solicitacao}.zip",
                ),
            ):
                resultados = consultar_e_baixar_itens_lote(page, itens, tmp)

        self.assertEqual(len(resultados), 2)
        self.assertEqual({r["numero_solicitacao"] for r in resultados}, {"1001", "1002"})
        self.assertTrue(all(r.get("baixado_agora") for r in resultados))

    def test_consultar_e_baixar_propaga_modal_erro_portal_durante_download(self) -> None:
        page = _FakePagePaginacao(next_visible=False)
        with tempfile.TemporaryDirectory() as tmp:
            itens = [
                {"id": 1, "numero_solicitacao": "1001", "data_inicio": "01/01/2026", "data_fim": "01/01/2026"},
            ]
            with (
                patch(
                    "src.download_eventos._baixar_com_retentativa",
                    side_effect=PortalInstabilidadeError("Portal eSocial exibiu erro interno/ticket: Ops!"),
                ),
            ):
                with self.assertRaises(PortalInstabilidadeError):
                    consultar_e_baixar_itens_lote(page, itens, tmp)

    def test_consultar_e_baixar_propaga_modal_erro_portal_quando_sobram_pendentes(self) -> None:
        page = _FakePagePaginacao(next_visible=False)
        with tempfile.TemporaryDirectory() as tmp:
            itens = [
                {"id": 99, "numero_solicitacao": "9999", "data_inicio": "01/01/2026", "data_fim": "01/01/2026"},
            ]
            with patch(
                "src.download_eventos.verificar_modal_erro_portal",
                side_effect=PortalInstabilidadeError("Portal eSocial exibiu erro interno/ticket: Ops!"),
            ):
                with self.assertRaises(PortalInstabilidadeError):
                    consultar_e_baixar_itens_lote(page, itens, tmp)

    def test_consultar_e_baixar_forcar_redownload_rebaixa_arquivo_existente(self) -> None:
        page = _FakePagePaginacao(next_visible=False)
        with tempfile.TemporaryDirectory() as tmp:
            arq_antigo = Path(tmp) / "1001.zip"
            arq_antigo.write_bytes(b"antigo")
            itens = [
                {
                    "id": 1,
                    "numero_solicitacao": "1001",
                    "status": "Baixado",
                    "arquivo_baixado": str(arq_antigo),
                    "data_inicio": "01/01/2026",
                    "data_fim": "01/01/2026",
                },
            ]
            with (
                patch("src.download_eventos.verificar_modal_erro_portal"),
                patch(
                    "src.download_eventos._baixar_com_retentativa",
                    side_effect=lambda page, numero_solicitacao, pasta_destino, timeout_ms: Path(pasta_destino) / f"{numero_solicitacao}.zip",
                ) as mock_baixar,
            ):
                resultados = consultar_e_baixar_itens_lote(
                    page, itens, tmp, forcar_redownload=True
                )

        mock_baixar.assert_called_once()
        self.assertEqual(len(resultados), 1)
        self.assertTrue(resultados[0].get("baixado_agora"))

    def test_consultar_e_baixar_respeita_limite_10_paginas_e_slow_mo_80(self) -> None:
        self.assertEqual(MAX_PAGINAS_CONSULTA, 10)
        self.assertEqual(DELAY_SLOW_MO_MS, 80)

        page = _FakePagePaginacao(next_visible=True)
        paginas_vistas: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            itens = [
                {"id": 99, "numero_solicitacao": "9999", "data_inicio": "01/12/2026", "data_fim": "31/12/2026"},
            ]
            with (
                patch("src.download_eventos.verificar_modal_erro_portal"),
                patch("src.download_eventos._avancar_proxima_pagina", return_value=True) as mock_avancar,
            ):
                resultados = consultar_e_baixar_itens_lote(
                    page,
                    itens,
                    tmp,
                    progresso_pagina_cb=lambda pag, _linhas, _pend: paginas_vistas.append(pag),
                )

        self.assertEqual(len(paginas_vistas), 10)
        self.assertEqual(mock_avancar.call_count, 9)
        self.assertEqual(len(resultados), 1)
        self.assertEqual(resultados[0]["status"], "Não localizado")
