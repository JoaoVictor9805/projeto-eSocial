from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
import logging
import re
import threading
import traceback
from typing import Callable, Literal

ModoLog = Literal["user", "dev"]

_NIVEL_LOGGER_PARA_PADRAO = {
    logging.DEBUG: "DEBUG",
    logging.INFO: "INFO",
    logging.WARNING: "AVISO",
    logging.ERROR: "ERRO",
    logging.CRITICAL: "ERRO",
}

_MODULOS_AMIGAVEIS = {
    "src.login_govbr": "login_govbr",
    "src.perfil_esocial": "perfil_esocial",
    "src.solicitacao_eventos": "solicitacao",
    "src.download_eventos": "download",
    "src.importacao_planilha": "importacao",
    "src.orquestrador": "orquestrador",
    "src.repositorio_sqlite": "sqlite",
    "src.ui_app": "ui",
}


@dataclass(frozen=True)
class RegistroLog:
    """Entrada estruturada de log com suporte a exibição User e Dev."""

    timestamp: str
    canal: ModoLog
    nivel: str
    etapa: str
    mensagem: str
    modulo: str = ""
    detalhe_tecnico: str = ""

    def visivel_em(self, modo: ModoLog) -> bool:
        if modo == "dev":
            return True
        return self.canal == "user"

    def formatar(self, modo: ModoLog) -> str:
        if modo == "user":
            return f"[{self.timestamp}] [{self.nivel}] [{self.etapa}] {self.mensagem}"

        origem = self.modulo or self.etapa
        linha = f"[{self.timestamp}] [{self.nivel}] [{origem}] {self.mensagem}"
        if self.detalhe_tecnico:
            return f"{linha}\n{self.detalhe_tecnico}"
        return linha


def traduzir_erro_usuario(exc: BaseException | str, contexto: str = "") -> str:
    """Converte exceções técnicas em mensagens padronizadas e compreensíveis ao usuário."""
    texto = str(exc or "").strip()
    lower = texto.lower()
    nome_exc = type(exc).__name__.lower() if isinstance(exc, BaseException) else ""

    if (
        "govbrindisponivel" in nome_exc
        or "portalinstabilidade" in nome_exc
        or any(
            termo in lower
            for termo in (
                "indispon",
                "502",
                "503",
                "bad gateway",
                "service unavailable",
                "ticket",
                "não foi possível concluir",
            )
        )
    ):
        return "O portal gov.br/eSocial está temporariamente instável ou indisponível."

    if "timeout" in nome_exc or "timeout" in lower or "timed out" in lower:
        return "Tempo limite excedido ao aguardar resposta do portal eSocial. Tente novamente."

    if "cancelad" in lower:
        return "Operação cancelada pelo usuário."

    if "certificado" in lower or "autentic" in lower or "login" in lower:
        return "Não foi possível concluir a autenticação com o certificado digital."

    if (
        "pedidoexistentenaolocalizado" in nome_exc
        or "solicitação não encontrada" in lower
        or "não foi localizado na tela de consulta" in lower
    ):
        return "Solicitação não encontrada na tela de Consulta do eSocial."

    if "data limite" in lower or "data inválida" in lower or "datalimiteportal" in nome_exc:
        return "O período informado excede a data limite permitida pelo portal eSocial."

    if "planilha" in lower or "xlsx" in lower or "colunas" in lower:
        return "Não foi possível importar a planilha. Verifique o formato e as colunas obrigatórias."

    if "limite diário" in lower or "limite diario" in lower:
        return texto

    if contexto:
        return f"Não foi possível concluir {contexto}. Consulte o Log Dev para detalhes técnicos."
    return "Ocorreu uma falha inesperada na operação. Consulte o Log Dev para detalhes técnicos."


def limpar_mensagem_usuario(msg: str) -> tuple[str, str, str]:
    """
    Normaliza uma mensagem de status em (nivel, etapa, mensagem_limpa) para o Log User.
    Remove tags técnicas internas como '[FASE 1 - SO]' ou prefixos redundantes.
    """
    texto = str(msg or "").strip()
    if not texto:
        return "INFO", "SISTEMA", ""

    etapa = "SISTEMA"
    nivel = "INFO"

    m_tag = re.match(r"^\[([^\]]+)\]\s*(.*)$", texto)
    if m_tag:
        tag = m_tag.group(1).strip().upper()
        resto = m_tag.group(2).strip()
        if tag in ("PORTAL", "SOLICITACAO", "SOLICITAÇÃO"):
            etapa = "SOLICITAÇÃO"
            texto = resto or texto
        elif tag in ("CONSULTA", "DOWNLOAD"):
            etapa = tag
            texto = resto or texto
        elif tag in ("IMPORTACAO", "IMPORTAÇÃO"):
            etapa = "IMPORTAÇÃO"
            texto = resto or texto
        elif tag == "GOV.BR INDISPONÍVEL":
            etapa = "PORTAL"
            nivel = "AVISO"
            texto = resto or texto
        elif tag == "SESSAO" or tag == "SESSÃO":
            etapa = "SESSÃO"
            texto = resto or texto

    lower = texto.lower()
    if any(p in lower for p in ("erro", "falha", "inválid", "excedido", "não foi possível")):
        if nivel == "INFO":
            nivel = "ERRO"
    elif any(p in lower for p in ("aviso", "instável", "aguardando", "cancelad", "pulando")):
        if nivel == "INFO":
            nivel = "AVISO"
    elif any(p in lower for p in ("sucesso", "concluíd", "finalizado", "solicitado", "baixado")):
        if nivel == "INFO":
            nivel = "OK"

    if etapa == "SISTEMA":
        if any(p in lower for p in ("certificado", "autentic", "navegador", "gov.br", "login")):
            etapa = "LOGIN"
        elif any(p in lower for p in ("lote", "solicit", "data limite", "período")):
            etapa = "SOLICITAÇÃO"
        elif any(p in lower for p in ("consult", "baixad", "download")):
            etapa = "CONSULTA"
        elif "planilha" in lower or "importa" in lower:
            etapa = "IMPORTAÇÃO"
        elif "sessão" in lower or "logout" in lower:
            etapa = "SESSÃO"

    return nivel, etapa, texto


class GerenciadorLogs:
    """Armazena e filtra logs em memória para os modos User e Dev de forma thread-safe."""

    def __init__(self, max_registros: int = 4000) -> None:
        self._lock = threading.Lock()
        self._registros: deque[RegistroLog] = deque(maxlen=max_registros)
        self._on_novo_registro: Callable[[RegistroLog], None] | None = None

    def definir_callback(self, callback: Callable[[RegistroLog], None] | None) -> None:
        with self._lock:
            self._on_novo_registro = callback

    def _adicionar(self, registro: RegistroLog) -> RegistroLog:
        with self._lock:
            self._registros.append(registro)
            cb = self._on_novo_registro
        if cb is not None:
            cb(registro)
        return registro

    def registrar_usuario(
        self,
        mensagem: str,
        etapa: str = "",
        nivel: str = "",
    ) -> RegistroLog:
        nivel_inf, etapa_inf, texto_limpo = limpar_mensagem_usuario(mensagem)
        reg = RegistroLog(
            timestamp=datetime.now().strftime("%H:%M:%S"),
            canal="user",
            nivel=(nivel or nivel_inf).upper(),
            etapa=(etapa or etapa_inf).upper(),
            mensagem=texto_limpo,
        )
        return self._adicionar(reg)

    def registrar_dev(
        self,
        mensagem: str,
        nivel: str = "INFO",
        modulo: str = "app",
        detalhe_tecnico: str = "",
    ) -> RegistroLog:
        reg = RegistroLog(
            timestamp=datetime.now().strftime("%H:%M:%S"),
            canal="dev",
            nivel=nivel.upper(),
            etapa="DEV",
            mensagem=str(mensagem or "").strip(),
            modulo=modulo,
            detalhe_tecnico=detalhe_tecnico.rstrip(),
        )
        return self._adicionar(reg)

    def renderizar_texto(self, modo: ModoLog) -> str:
        with self._lock:
            linhas = [reg.formatar(modo) for reg in self._registros if reg.visivel_em(modo)]
        if not linhas:
            return ""
        return "\n".join(linhas) + "\n"


class UILogDevHandler(logging.Handler):
    """Encaminha registros do logger Python ('RoboESocial') para o canal Dev do GerenciadorLogs."""

    def __init__(self, gerenciador: GerenciadorLogs, level: int = logging.DEBUG) -> None:
        super().__init__(level=level)
        self._gerenciador = gerenciador

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(record, "ocultar_ui_dev", False):
            return
        try:
            msg = record.getMessage()
            detalhe = ""
            if record.exc_info:
                detalhe = "".join(traceback.format_exception(*record.exc_info)).rstrip()
            elif record.stack_info:
                detalhe = str(record.stack_info).rstrip()

            modulo = _MODULOS_AMIGAVEIS.get(record.name, record.module or record.name)
            nivel = _NIVEL_LOGGER_PARA_PADRAO.get(record.levelno, record.levelname)
            self._gerenciador.registrar_dev(
                mensagem=msg,
                nivel=nivel,
                modulo=modulo,
                detalhe_tecnico=detalhe,
            )
        except Exception:
            self.handleError(record)
