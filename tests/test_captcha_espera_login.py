import threading
import unittest
from unittest.mock import MagicMock, patch

from src import login_govbr, orquestrador


class TestCiclosECaptchaLogin(unittest.TestCase):
    def test_constantes_ciclo_atualizadas(self) -> None:
        self.assertEqual(orquestrador.SOLICITACOES_POR_CICLO_NAVEGADOR, 24)
        self.assertEqual(orquestrador.EMPRESAS_POR_CICLO_CONSULTA, 12)
        self.assertEqual(login_govbr.ESPERA_RESOLUCAO_CAPTCHA_S, 120)

    def test_captcha_resolvido_manualmente_retoma_sem_fechar_navegador(self) -> None:
        mensagens_status: list[str] = []

        with (
            patch("src.login_govbr.fechar_navegador") as mock_fechar,
            patch("src.login_govbr.liberar_porta_se_ocupada"),
            patch("src.login_govbr.iniciar_chrome_hibrido"),
            patch("src.login_govbr.obter_janela_chrome", return_value=MagicMock()),
            patch("src.login_govbr.focar_janela_segura"),
            patch("src.login_govbr.time.sleep"),
            patch("src.login_govbr.clicar_botao_govbr_garantido", return_value=True),
            patch(
                "src.login_govbr.clicar_botao_certificado_garantido",
                side_effect=login_govbr.CaptchaDetectadoException("hCaptcha detectado"),
            ),
            patch("src.login_govbr._janela_chrome_ja_no_portal", return_value=False),
            patch("src.login_govbr.detectar_presenca_2fa_uia", return_value=False),
            patch("src.login_govbr.detectar_presenca_captcha", side_effect=[True, False]),
            patch("src.login_govbr.localizar_imagem", return_value=None),
            patch("src.login_govbr.selecionar_e_confirmar_certificado", return_value=True) as mock_sel,
        ):
            res = login_govbr.autenticar_com_certificado(
                cert_alvo="EMPRESA TESTE:12345678000199",
                max_tentativas_captcha=2,
                max_tentativas_portal=1,
                espera_captcha_manual_s=10,
                status_callback=mensagens_status.append,
            )

        self.assertTrue(res.sucesso)
        self.assertEqual(res.status, "SUCESSO")
        self.assertEqual(mock_sel.call_count, 1)
        # Só fecha antes de abrir na 1ª tentativa; não fecha durante a espera do captcha
        self.assertEqual(mock_fechar.call_count, 1)
        self.assertTrue(any("hCaptcha detectado!" in m for m in mensagens_status))

    def test_captcha_timeout_fecha_navegador_e_tenta_novamente(self) -> None:
        with (
            patch("src.login_govbr.fechar_navegador") as mock_fechar,
            patch("src.login_govbr.liberar_porta_se_ocupada"),
            patch("src.login_govbr.iniciar_chrome_hibrido"),
            patch("src.login_govbr.obter_janela_chrome", return_value=MagicMock()),
            patch("src.login_govbr.focar_janela_segura"),
            patch("src.login_govbr.time.sleep"),
            patch("src.login_govbr.clicar_botao_govbr_garantido", return_value=True),
            patch(
                "src.login_govbr.clicar_botao_certificado_garantido",
                side_effect=login_govbr.CaptchaDetectadoException("hCaptcha persistente"),
            ),
            patch("src.login_govbr._janela_chrome_ja_no_portal", return_value=False),
            patch("src.login_govbr.detectar_presenca_2fa_uia", return_value=False),
            patch("src.login_govbr.detectar_presenca_captcha", return_value=True),
        ):
            res = login_govbr.autenticar_com_certificado(
                cert_alvo="EMPRESA TESTE:12345678000199",
                max_tentativas_captcha=2,
                max_tentativas_portal=1,
                espera_captcha_manual_s=2,
            )

        self.assertFalse(res.sucesso)
        self.assertEqual(res.status, "FALHA_PORTAL")
        self.assertIn("Captcha", res.mensagem)
        # 2 aberturas + 2 fechamentos pós-timeout + 1 fechamento final de falha_portal
        self.assertEqual(mock_fechar.call_count, 5)

    def test_captcha_cancelado_pelo_usuario_durante_espera(self) -> None:
        stop_event = threading.Event()

        def _cancelar_no_primeiro_check() -> bool:
            stop_event.set()
            return True

        with (
            patch("src.login_govbr.fechar_navegador") as mock_fechar,
            patch("src.login_govbr.liberar_porta_se_ocupada"),
            patch("src.login_govbr.iniciar_chrome_hibrido"),
            patch("src.login_govbr.obter_janela_chrome", return_value=MagicMock()),
            patch("src.login_govbr.focar_janela_segura"),
            patch("src.login_govbr.time.sleep"),
            patch("src.login_govbr.clicar_botao_govbr_garantido", return_value=True),
            patch(
                "src.login_govbr.clicar_botao_certificado_garantido",
                side_effect=login_govbr.CaptchaDetectadoException("hCaptcha detectado"),
            ),
            patch("src.login_govbr._janela_chrome_ja_no_portal", return_value=False),
            patch("src.login_govbr.detectar_presenca_2fa_uia", return_value=False),
            patch("src.login_govbr.detectar_presenca_captcha", side_effect=_cancelar_no_primeiro_check),
        ):
            res = login_govbr.autenticar_com_certificado(
                cert_alvo="EMPRESA TESTE:12345678000199",
                max_tentativas_captcha=2,
                max_tentativas_portal=1,
                espera_captcha_manual_s=10,
                stop_event=stop_event,
            )

        self.assertFalse(res.sucesso)
        self.assertEqual(res.status, "CANCELADO")
        self.assertEqual(mock_fechar.call_count, 2)


if __name__ == "__main__":
    unittest.main()
