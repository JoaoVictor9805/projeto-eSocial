import logging
import unittest

from src.logs_app import (
    GerenciadorLogs,
    UILogDevHandler,
    limpar_mensagem_usuario,
    traduzir_erro_usuario,
)


class TestLogsApp(unittest.TestCase):
    def test_separacao_user_e_dev_com_historico(self) -> None:
        eventos_recebidos: list[str] = []
        ger = GerenciadorLogs()
        ger.definir_callback(lambda r: eventos_recebidos.append(f"{r.canal}:{r.mensagem}"))

        ger.registrar_usuario("Lote #10 iniciado com 3 empresa(s).")
        ger.registrar_dev("Clicando em #sairAplicacao via Playwright", nivel="DEBUG", modulo="perfil_esocial")
        ger.registrar_usuario("Solicitação enviada com sucesso.", etapa="SOLICITAÇÃO", nivel="OK")

        texto_user = ger.renderizar_texto("user")
        texto_dev = ger.renderizar_texto("dev")

        self.assertIn("Lote #10 iniciado com 3 empresa(s).", texto_user)
        self.assertIn("Solicitação enviada com sucesso.", texto_user)
        self.assertNotIn("#sairAplicacao", texto_user)
        self.assertNotIn("Playwright", texto_user)

        self.assertIn("Lote #10 iniciado com 3 empresa(s).", texto_dev)
        self.assertIn("Clicando em #sairAplicacao via Playwright", texto_dev)
        self.assertIn("[DEBUG] [perfil_esocial]", texto_dev)
        self.assertEqual(len(eventos_recebidos), 3)

    def test_handler_captura_logger_e_respeita_ocultar_ui_dev(self) -> None:
        ger = GerenciadorLogs()
        handler = UILogDevHandler(ger, level=logging.DEBUG)
        logger = logging.getLogger("RoboESocial.Test")
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        logger.addHandler(handler)
        try:
            logger.debug("Checagem cromática de captcha concluída")
            logger.info("Mensagem espelhada do status_cb", extra={"ocultar_ui_dev": True})
            try:
                raise RuntimeError("Timeout waiting for selector #btnSalvar")
            except RuntimeError:
                logger.exception("Falha ao clicar no botão")
        finally:
            logger.removeHandler(handler)

        texto_user = ger.renderizar_texto("user")
        texto_dev = ger.renderizar_texto("dev")

        self.assertEqual(texto_user, "")
        self.assertIn("Checagem cromática de captcha concluída", texto_dev)
        self.assertNotIn("Mensagem espelhada do status_cb", texto_dev)
        self.assertIn("Falha ao clicar no botão", texto_dev)
        self.assertIn("Timeout waiting for selector #btnSalvar", texto_dev)

    def test_traduzir_erro_usuario_oculta_detalhes_tecnicos(self) -> None:
        err_timeout = TimeoutError("Locator.click: Timeout 30000ms exceeded on #sairAplicacao")
        msg = traduzir_erro_usuario(err_timeout, "a consulta")
        self.assertNotIn("30000ms", msg)
        self.assertNotIn("#sairAplicacao", msg)
        self.assertIn("Tempo limite excedido", msg)

        err_generico = ValueError("chave interna X99 quebrada")
        msg_gen = traduzir_erro_usuario(err_generico, "a solicitação")
        self.assertNotIn("X99", msg_gen)
        self.assertIn("Consulte o Log Dev", msg_gen)

    def test_limpar_mensagem_usuario_padroniza_tags(self) -> None:
        nivel, etapa, msg = limpar_mensagem_usuario("[PORTAL] Data limite identificada: 10/12/2026.")
        self.assertEqual(nivel, "INFO")
        self.assertEqual(etapa, "SOLICITAÇÃO")
        self.assertEqual(msg, "Data limite identificada: 10/12/2026.")


if __name__ == "__main__":
    unittest.main()
