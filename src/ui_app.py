import calendar
import logging
import os
import re
import subprocess
import sys
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from tkinter import TclError, filedialog, messagebox
from typing import Any, Callable

import customtkinter as ctk
from PIL import Image, ImageDraw

from src.importacao_planilha import importar_empresas_planilha
from src.login_govbr import CERTIFICADO_PADRAO, matar_processos_chrome_automacao
from src.logs_app import (
    GerenciadorLogs,
    ModoLog,
    RegistroLog,
    UILogDevHandler,
    traduzir_erro_usuario,
)
from src.orquestrador import (
    executar_consulta_lotes_downloads,
    executar_lote_solicitacoes,
    validar_limite_diario_por_cnpj,
)
from src.perfil_esocial import GovBrIndisponivelError, normalizar_cnpj
from src.repositorio_sqlite import DIAS_EXPIRACAO_LOTE, RepositorioESocial
from src.solicitacao_eventos import _separar_hora_minuto, _validar_data_br

ROOT_DIR = Path(__file__).resolve().parent.parent


def _obter_pasta_downloads_padrao() -> Path:
    if getattr(sys, "frozen", False):
        return Path.home() / "Documents" / "RoboESocial" / "downloads"
    return ROOT_DIR / "downloads"


PASTA_DOWNLOADS_PADRAO = _obter_pasta_downloads_padrao()
EMPRESAS_POR_PAGINA = 20

ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")
ctk.ThemeManager.theme["CTkEntry"]["corner_radius"] = 0


def _criar_icone_lixeira(tamanho: int = 16) -> ctk.CTkImage:
    """Desenha um ícone minimalista de lixeira em alta resolução para os cards de lote."""
    escala = 4
    lado = tamanho * escala

    def _desenhar(cor: tuple[int, int, int, int]) -> Image.Image:
        img = Image.new("RGBA", (lado, lado), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        traco = max(3, escala)
        # Alça superior e tampa
        draw.line([(24, 10), (40, 10)], fill=cor, width=traco)
        draw.line([(24, 10), (24, 16)], fill=cor, width=traco)
        draw.line([(40, 10), (40, 16)], fill=cor, width=traco)
        draw.line([(12, 16), (52, 16)], fill=cor, width=traco)
        # Corpo da lixeira
        draw.polygon([(17, 16), (20, 54), (44, 54), (47, 16)], outline=cor, width=traco)
        # Hastes internas
        draw.line([(27, 25), (28, 45)], fill=cor, width=traco)
        draw.line([(37, 25), (36, 45)], fill=cor, width=traco)
        return img.resize((tamanho, tamanho), Image.Resampling.LANCZOS)

    return ctk.CTkImage(
        light_image=_desenhar((85, 92, 100, 255)),
        dark_image=_desenhar((190, 196, 204, 255)),
        size=(tamanho, tamanho),
    )


def _validar_config_periodo(
    data_inicio: str,
    data_fim: str,
    hora_inicio: str,
    hora_fim: str,
) -> dict[str, Any]:
    """Valida datas DD/MM/AAAA e horários (obrigatórios apenas quando início == fim)."""
    dt_ini = _validar_data_br(data_inicio)
    dt_fim = _validar_data_br(data_fim)

    d1 = datetime.strptime(dt_ini, "%d/%m/%Y")
    d2 = datetime.strptime(dt_fim, "%d/%m/%Y")
    if d2 < d1:
        raise ValueError("A data final não pode ser anterior à data inicial.")

    if dt_ini == dt_fim:
        h_ini, m_ini = _separar_hora_minuto(hora_inicio or "00:00")
        h_fim, m_fim = _separar_hora_minuto(hora_fim or "23:50")
        if (int(h_fim), int(m_fim)) < (int(h_ini), int(m_ini)):
            raise ValueError("O horário final não pode ser anterior ao horário inicial no mesmo dia.")
        return {
            "data_inicio": dt_ini,
            "data_fim": dt_fim,
            "hora_inicio": f"{h_ini}:{m_ini}",
            "hora_fim": f"{h_fim}:{m_fim}",
        }

    return {
        "data_inicio": dt_ini,
        "data_fim": dt_fim,
        "hora_inicio": None,
        "hora_fim": None,
    }


def _dividir_periodo_por_mes(periodo: dict[str, Any]) -> list[dict[str, Any]]:
    """Divide períodos maiores que 1 mês por mês calendário (cada sub-período <= 31 dias)."""
    d1 = datetime.strptime(periodo["data_inicio"], "%d/%m/%Y").date()
    d2 = datetime.strptime(periodo["data_fim"], "%d/%m/%Y").date()
    subperiodos: list[dict[str, Any]] = []
    cur = d1
    while cur <= d2:
        ultimo_dia = calendar.monthrange(cur.year, cur.month)[1]
        fim_sub = min(d2, cur.replace(day=ultimo_dia))
        if cur == fim_sub:
            subperiodos.append({
                "data_inicio": cur.strftime("%d/%m/%Y"),
                "data_fim": fim_sub.strftime("%d/%m/%Y"),
                "hora_inicio": periodo.get("hora_inicio") or "00:00",
                "hora_fim": periodo.get("hora_fim") or "23:50",
            })
        else:
            subperiodos.append({
                "data_inicio": cur.strftime("%d/%m/%Y"),
                "data_fim": fim_sub.strftime("%d/%m/%Y"),
                "hora_inicio": None,
                "hora_fim": None,
            })
        cur = fim_sub + timedelta(days=1)
    return subperiodos


def _cor_status(status: str) -> str:
    """Define a cor de destaque do status no relatório do lote."""
    s = (status or "").lower()
    if s == "baixado":
        return "#2e8b57"
    if "estimativa" in s:
        return "#17a2b8"
    if "indispon" in s or "nenhum evento" in s or "sem registros" in s or "finalizado" in s:
        return "#6c757d"
    if "disponível" in s or "disponivel" in s:
        return "#1f6aa5"
    if "erro" in s or "não localizado" in s or "cancelado" in s or "data inválida" in s:
        return "#c0392b"
    return "#b7791f"


_SLOTS_DATA = (0, 1, 3, 4, 6, 7, 8, 9)
_TEMPLATE_DATA = "__/__/____"
_SLOTS_HORA = (0, 1, 3, 4)
_TEMPLATE_HORA = "__:__"


def _normalizar_data_especial(texto: str) -> str:
    m_iso = re.fullmatch(r"\s*(\d{4})-(\d{2})-(\d{2})\s*", texto)
    if m_iso:
        return f"{m_iso.group(3)}{m_iso.group(2)}{m_iso.group(1)}"
    return texto


def _normalizar_hora_especial(texto: str) -> str:
    m_hora = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", texto)
    if m_hora:
        return f"{int(m_hora.group(1)):02d}{m_hora.group(2)}"
    return texto


def _normalizar_buffer_mascara(
    texto_atual: str,
    template: str,
    slots: tuple[int, ...],
    normalizar_especial: Callable[[str], str] | None = None,
) -> list[str]:
    """Constrói o template fixo mantendo sempre os separadores nos índices originais."""
    texto = str(texto_atual or "")
    tam = len(template)
    separadores = [(i, ch) for i, ch in enumerate(template) if ch != "_"]
    if len(texto) == tam and all(texto[i] == ch for i, ch in separadores):
        buf = list(texto)
        for s in slots:
            if not buf[s].isdigit():
                buf[s] = "_"
        return buf

    texto_norm = normalizar_especial(texto) if normalizar_especial else texto
    digitos = "".join(ch for ch in texto_norm if ch.isdigit())[: len(slots)]

    buf = list(template)
    for idx_d, ch in enumerate(digitos):
        buf[slots[idx_d]] = ch
    return buf


def _normalizar_buffer_data(texto_atual: str) -> list[str]:
    """Constrói o template fixo DD/MM/AAAA (10 chars) mantendo sempre as barras '/'."""
    return _normalizar_buffer_mascara(
        texto_atual, _TEMPLATE_DATA, _SLOTS_DATA, _normalizar_data_especial
    )


def _normalizar_buffer_hora(texto_atual: str) -> list[str]:
    """Constrói o template fixo HH:MM (5 chars) mantendo sempre os dois pontos ':'."""
    return _normalizar_buffer_mascara(
        texto_atual, _TEMPLATE_HORA, _SLOTS_HORA, _normalizar_hora_especial
    )


def _proximo_slot_mascara(pos: int, slots: tuple[int, ...], tamanho: int) -> int:
    for s in slots:
        if s >= pos:
            return s
    return tamanho


def _anterior_slot_mascara(pos: int, slots: tuple[int, ...]) -> int | None:
    for s in reversed(slots):
        if s < pos:
            return s
    return None


def _aplicar_edicao_mascara(
    texto_atual: str,
    acao: str,
    idx: int,
    template: str,
    slots: tuple[int, ...],
    sel_ini: int | None = None,
    sel_fim: int | None = None,
    char: str = "",
    normalizar_especial: Callable[[str], str] | None = None,
) -> tuple[str, int]:
    """Aplica edição em campo mascarado preservando separadores fixos."""
    tamanho = len(template)
    buf = _normalizar_buffer_mascara(texto_atual, template, slots, normalizar_especial)
    tem_sel = sel_ini is not None and sel_fim is not None and sel_ini != sel_fim

    if acao == "insert":
        texto_in = str(char or "")
        if normalizar_especial:
            texto_in = normalizar_especial(texto_in)
        digitos_in = [ch for ch in texto_in if ch.isdigit()]
        if not digitos_in:
            return "".join(buf), idx
        if tem_sel:
            assert sel_ini is not None and sel_fim is not None
            for s in slots:
                if sel_ini <= s < sel_fim:
                    buf[s] = "_"
            pos = _proximo_slot_mascara(sel_ini, slots, tamanho)
        elif len(digitos_in) == 1 and idx >= tamanho and "_" in buf:
            pos = buf.index("_")
        else:
            pos = _proximo_slot_mascara(idx, slots, tamanho)

        for d in digitos_in:
            slot = _proximo_slot_mascara(pos, slots, tamanho)
            if slot >= tamanho:
                break
            buf[slot] = d
            pos = slot + 1
        return "".join(buf), _proximo_slot_mascara(pos, slots, tamanho)

    if acao == "backspace":
        if tem_sel:
            assert sel_ini is not None and sel_fim is not None
            for s in slots:
                if sel_ini <= s < sel_fim:
                    buf[s] = "_"
            return "".join(buf), _proximo_slot_mascara(sel_ini, slots, tamanho)
        slot_ant = _anterior_slot_mascara(idx, slots)
        if slot_ant is not None:
            buf[slot_ant] = "_"
            return "".join(buf), slot_ant
        return "".join(buf), 0

    if acao == "delete":
        if tem_sel:
            assert sel_ini is not None and sel_fim is not None
            for s in slots:
                if sel_ini <= s < sel_fim:
                    buf[s] = "_"
            return "".join(buf), _proximo_slot_mascara(sel_ini, slots, tamanho)
        slot_prox = _proximo_slot_mascara(idx, slots, tamanho)
        if slot_prox < tamanho:
            buf[slot_prox] = "_"
            return "".join(buf), slot_prox
        return "".join(buf), tamanho

    return "".join(buf), idx


def _aplicar_edicao_mascara_data(
    texto_atual: str,
    acao: str,
    idx: int,
    sel_ini: int | None = None,
    sel_fim: int | None = None,
    char: str = "",
) -> tuple[str, int]:
    """Aplica edição em campo de data DD/MM/AAAA preservando as barras '/' nos índices 2 e 5."""
    return _aplicar_edicao_mascara(
        texto_atual=texto_atual,
        acao=acao,
        idx=idx,
        template=_TEMPLATE_DATA,
        slots=_SLOTS_DATA,
        sel_ini=sel_ini,
        sel_fim=sel_fim,
        char=char,
        normalizar_especial=_normalizar_data_especial,
    )


def _aplicar_edicao_mascara_hora(
    texto_atual: str,
    acao: str,
    idx: int,
    sel_ini: int | None = None,
    sel_fim: int | None = None,
    char: str = "",
) -> tuple[str, int]:
    """Aplica edição em campo de horário HH:MM preservando os dois pontos ':' no índice 2."""
    return _aplicar_edicao_mascara(
        texto_atual=texto_atual,
        acao=acao,
        idx=idx,
        template=_TEMPLATE_HORA,
        slots=_SLOTS_HORA,
        sel_ini=sel_ini,
        sel_fim=sel_fim,
        char=char,
        normalizar_especial=_normalizar_hora_especial,
    )


def _instalar_mascara(
    entry: ctk.CTkEntry,
    template: str,
    slots: tuple[int, ...],
    normalizar_especial: Callable[[str], str] | None = None,
    on_change: Callable[[], None] | None = None,
) -> None:
    """Instala máscara fixa no CTkEntry impedindo a remoção dos separadores."""
    tk_ent = getattr(entry, "_entry", entry)

    def _esta_desabilitado() -> bool:
        try:
            return str(entry.cget("state") or "normal") == "disabled"
        except Exception:
            return False

    def _ler_selecao() -> tuple[int | None, int | None]:
        try:
            if tk_ent.selection_present():
                return int(tk_ent.index("sel.first")), int(tk_ent.index("sel.last"))
        except Exception:
            pass
        return None, None

    def _aplicar(acao: str, char: str = "") -> str:
        if _esta_desabilitado():
            return "break"
        atual = tk_ent.get()
        idx = int(tk_ent.index("insert"))
        sel_ini, sel_fim = _ler_selecao()
        novo, novo_idx = _aplicar_edicao_mascara(
            atual,
            acao,
            idx,
            template,
            slots,
            sel_ini,
            sel_fim,
            char,
            normalizar_especial,
        )
        tk_ent.delete(0, "end")
        tk_ent.insert(0, novo)
        tk_ent.icursor(novo_idx)
        if on_change:
            on_change()
        return "break"

    def _on_key(event: Any) -> str | None:
        if _esta_desabilitado():
            return "break"
        keysym = getattr(event, "keysym", "") or ""
        state = int(getattr(event, "state", 0) or 0)
        ctrl = bool(state & 0x4)

        if keysym in ("Left", "Right", "Home", "End", "Tab", "ISO_Left_Tab", "Shift_L", "Shift_R", "Control_L", "Control_R"):
            return None
        if ctrl and keysym.lower() in ("c", "a"):
            return None
        if ctrl and keysym.lower() == "v":
            return _on_paste(event)
        if ctrl and keysym.lower() == "x":
            return _on_cut(event)
        if keysym == "BackSpace":
            return _aplicar("backspace")
        if keysym == "Delete":
            return _aplicar("delete")

        char = getattr(event, "char", "") or ""
        if char and char.isprintable():
            return _aplicar("insert", char)
        return "break"

    def _on_paste(_event: Any = None) -> str:
        if _esta_desabilitado():
            return "break"
        try:
            clip = tk_ent.clipboard_get()
        except Exception:
            return "break"
        return _aplicar("insert", clip)

    def _on_cut(_event: Any = None) -> str:
        if _esta_desabilitado():
            return "break"
        sel_ini, sel_fim = _ler_selecao()
        if sel_ini is not None and sel_fim is not None and sel_ini != sel_fim:
            try:
                trecho = tk_ent.get()[sel_ini:sel_fim]
                tk_ent.clipboard_clear()
                tk_ent.clipboard_append(trecho)
            except Exception:
                pass
            return _aplicar("delete")
        return "break"

    def _on_focus_out(_event: Any = None) -> None:
        if _esta_desabilitado():
            return
        atual = tk_ent.get()
        norm = "".join(_normalizar_buffer_mascara(atual, template, slots, normalizar_especial))
        if norm != atual:
            tk_ent.delete(0, "end")
            tk_ent.insert(0, norm)
        if on_change:
            on_change()

    tk_ent.bind("<KeyPress>", _on_key)
    tk_ent.bind("<<Paste>>", _on_paste)
    tk_ent.bind("<<Cut>>", _on_cut)
    tk_ent.bind("<FocusOut>", _on_focus_out)


def _instalar_mascara_data(
    entry: ctk.CTkEntry,
    on_change: Callable[[], None] | None = None,
) -> None:
    """Instala máscara DD/MM/AAAA no CTkEntry impedindo a remoção das barras '/'."""
    _instalar_mascara(
        entry,
        _TEMPLATE_DATA,
        _SLOTS_DATA,
        normalizar_especial=_normalizar_data_especial,
        on_change=on_change,
    )


def _instalar_mascara_hora(
    entry: ctk.CTkEntry,
    on_change: Callable[[], None] | None = None,
) -> None:
    """Instala máscara HH:MM no CTkEntry impedindo a remoção dos dois pontos ':'."""
    _instalar_mascara(
        entry,
        _TEMPLATE_HORA,
        _SLOTS_HORA,
        normalizar_especial=_normalizar_hora_especial,
        on_change=on_change,
    )


def _definir_texto_entry(entry: ctk.CTkEntry, valor: str) -> None:
    """Atualiza o texto de um CTkEntry mesmo que esteja temporariamente desabilitado."""
    estado_atual = str(entry.cget("state") or "normal")
    if estado_atual == "disabled":
        entry.configure(state="normal")
    if entry.get() != valor:
        entry.delete(0, "end")
        entry.insert(0, valor)
    if estado_atual == "disabled":
        entry.configure(state="disabled")


def _atualizar_estado_campos_horario(
    ent_di: ctk.CTkEntry,
    ent_df: ctk.CTkEntry,
    ent_hi: ctk.CTkEntry,
    ent_hf: ctk.CTkEntry,
) -> None:
    """Habilita horário apenas quando início e fim são a mesma data preenchida; caso contrário, desabilita com opacidade reduzida."""
    dt_ini = ent_di.get().strip()
    dt_fim = ent_df.get().strip()
    mesmo_dia = bool(dt_ini) and "_" not in dt_ini and dt_ini == dt_fim

    tema_entry = ctk.ThemeManager.theme["CTkEntry"]
    if mesmo_dia:
        cfg = {
            "state": "normal",
            "fg_color": tema_entry["fg_color"],
            "border_color": tema_entry["border_color"],
            "text_color": tema_entry["text_color"],
        }
    else:
        cfg = {
            "state": "disabled",
            "fg_color": ("#EAECEF", "#26282A"),
            "border_color": ("#C8CDD2", "#3E4246"),
            "text_color": ("gray60", "gray45"),
        }
    ent_hi.configure(**cfg)
    ent_hf.configure(**cfg)


def _agrupar_itens_relatorio_por_empresa(itens: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Agrupa itens do lote por CNPJ e ordena os períodos de cada empresa cronologicamente."""
    grupos: dict[str, dict[str, Any]] = {}

    def _chave_periodo(it: dict[str, Any]) -> tuple[date, int]:
        try:
            dt = datetime.strptime(str(it.get("data_inicio") or ""), "%d/%m/%Y").date()
        except ValueError:
            dt = date.max
        return (dt, int(it.get("id") or 0))

    for it in itens:
        cnpj_dig = str(it.get("cnpj_digitos") or "")
        grupo = grupos.get(cnpj_dig)
        if grupo is None:
            grupo = {
                "cnpj_digitos": cnpj_dig,
                "cnpj_formatado": it.get("cnpj_formatado") or cnpj_dig,
                "razao_social": it.get("razao_social") or "",
                "itens": [],
            }
            grupos[cnpj_dig] = grupo
        elif not grupo["razao_social"] and it.get("razao_social"):
            grupo["razao_social"] = it["razao_social"]
        grupo["itens"].append(it)

    resultado = list(grupos.values())
    for g in resultado:
        g["itens"].sort(key=_chave_periodo)
    return resultado


class AppESocial(ctk.CTk):
    """Janela principal com navegação por abas à esquerda e troca de telas no mesmo container."""

    def __init__(self):
        super().__init__()
        self.title("eSocial - Automação de Solicitações e Downloads")
        self.geometry("1140x680")
        self.minsize(1040, 580)

        self.repo = RepositorioESocial()
        self.cancelar_event = threading.Event()
        self.em_execucao = False
        self._fechando = False
        self.protocol("WM_DELETE_WINDOW", self._ao_fechar_janela)

        hoje = datetime.now().strftime("%d/%m/%Y")
        self.periodo_padrao: dict[str, Any] = {
            "data_inicio": hoje,
            "data_fim": hoje,
            "hora_inicio": "00:00",
            "hora_fim": "23:50",
        }
        self.selecionados: dict[str, dict[str, Any]] = {}

        # Estado temporário da tela de configuração (Aba 1)
        self._cfg_vars_check: dict[str, ctk.BooleanVar] = {}
        self._cfg_campos_linha: dict[str, dict[str, ctk.CTkEntry]] = {}
        self._cfg_rascunho_linhas: dict[str, dict[str, str]] = {}
        self._cfg_selecionados_temp: set[str] = set()
        self._data_limite_portal: date | None = None
        self._data_limite_dia_ref: date | None = None
        self._pagina_atual: int = 1
        self._empresas_filtradas_atual: list[dict[str, Any]] = []
        self._busca_after_id: str | None = None
        self._paginacao_after_id: str | None = None
        self._todas_empresas_cache: list[dict[str, Any]] | None = None
        self._pool_linhas_empresas: list[dict[str, Any]] = []
        self._lbl_empresas_vazio: ctk.CTkLabel | None = None
        self._lotes_selecionados_ids: set[int] = set()
        self._dl_cards_lotes: dict[int, tuple[ctk.CTkFrame, ctk.CTkButton]] = {}
        self._pool_cards_lotes: list[dict[str, Any]] = []
        self._lbl_lotes_vazio: ctk.CTkLabel | None = None
        self._icone_lixeira: ctk.CTkImage = _criar_icone_lixeira(16)
        self._relatorio_render_id: int = 0
        self._relatorio_after_id: str | None = None
        self._relatorio_itens_cache: list[dict[str, Any]] = []
        self._relatorio_pagina_atual: int = 1
        self._relatorio_paginacao_after_id: str | None = None
        self._gaveta_periodo_aberta: bool = False
        self._gaveta_manual_aberta: bool = False
        self._manual_itens_rascunho: list[dict[str, Any]] = []
        self._manual_mapa_empresas: dict[str, dict[str, Any]] = {}
        self._modo_log: ModoLog = "user"
        self.gerenciador_logs = GerenciadorLogs()
        self.gerenciador_logs.definir_callback(self._ao_receber_registro_log)
        self._log_dev_handler = UILogDevHandler(self.gerenciador_logs, level=logging.DEBUG)
        logger_app = logging.getLogger("RoboESocial")
        if logger_app.level == logging.NOTSET or logger_app.level > logging.DEBUG:
            logger_app.setLevel(logging.DEBUG)
        logger_app.addHandler(self._log_dev_handler)

        removidos = self.repo.limpar_lotes_antigos(30)
        if removidos:
            logger_app.info("[SQLITE] %s lote(s) com mais de 30 dias removido(s) automaticamente.", removidos)

        self._montar_ui()
        self._recarregar_lista_empresas()
        self._recarregar_cards_downloads()

    def _montar_ui(self) -> None:
        # anchor="nw" posiciona os botões das abas alinhados à esquerda no topo
        self.tabs = ctk.CTkTabview(self, anchor="nw")
        self.tabs.pack(fill="both", expand=True, padx=14, pady=12)

        self.tab_solicitacao = self.tabs.add("Solicitação")
        self.tab_downloads = self.tabs.add("Consulta")

        self._montar_aba_solicitacao()
        self._montar_aba_downloads()

    # ==================================================================
    # TROCA DE SUBTELAS NO MESMO CONTAINER (SEM ABRIR JANELAS NOVAS)
    # ==================================================================
    def _mostrar_subtela_downloads(self, tela: ctk.CTkFrame) -> None:
        if tela is not self.view_dl_relatorio:
            self._cancelar_render_relatorio()
        for frame in (self.view_dl_principal, self.view_dl_relatorio):
            frame.pack_forget()
        tela.pack(fill="both", expand=True)

    # ==================================================================
    # ABA 1: SOLICITAÇÃO (CERTIFICADO + EXECUÇÃO + INTERRUPTOR CONFIG/LOGS)
    # ==================================================================
    def _montar_aba_solicitacao(self) -> None:
        v = self.tab_solicitacao

        # Card 1: Certificado Digital
        frame_cert = ctk.CTkFrame(v)
        frame_cert.pack(fill="x", padx=8, pady=(8, 6))

        ctk.CTkLabel(
            frame_cert, text="Certificado Digital:", font=ctk.CTkFont(size=13, weight="bold")
        ).pack(anchor="w", padx=12, pady=(8, 4))
        self.ent_certificado = ctk.CTkEntry(frame_cert)
        self.ent_certificado.insert(0, CERTIFICADO_PADRAO)
        self.ent_certificado.pack(fill="x", padx=12, pady=(0, 10))

        # Card 2: Barra de progresso à esquerda + botões Executar e Cancelar à direita
        frame_exec_card = ctk.CTkFrame(v)
        frame_exec_card.pack(fill="x", padx=8, pady=(4, 3))

        frame_exec = ctk.CTkFrame(frame_exec_card, fg_color="transparent")
        frame_exec.pack(fill="x", padx=12, pady=6)

        linha_sup = ctk.CTkFrame(frame_exec, fg_color="transparent")
        linha_sup.pack(fill="x")

        bloco_prog = ctk.CTkFrame(linha_sup, fg_color="transparent")
        bloco_prog.pack(side="left", fill="x", expand=True, padx=(0, 12))

        self.lbl_status_sol = ctk.CTkLabel(bloco_prog, text="Pronto.", anchor="w")
        self.lbl_status_sol.pack(fill="x", pady=(0, 4))

        self.prog_sol = ctk.CTkProgressBar(bloco_prog)
        self.prog_sol.set(0)
        self.prog_sol.pack(fill="x")

        bloco_btns = ctk.CTkFrame(linha_sup, fg_color="transparent")
        bloco_btns.pack(side="right", anchor="s")

        self.btn_executar_sol = ctk.CTkButton(
            bloco_btns,
            text="▶ Executar Solicitações",
            height=34,
            font=ctk.CTkFont(size=13),
            command=self._iniciar_solicitacoes,
        )
        self.btn_executar_sol.pack(side="left", padx=(0, 8))

        self.btn_cancelar_sol = ctk.CTkButton(
            bloco_btns,
            text="Cancelar",
            height=34,
            width=100,
            fg_color="#c0392b",
            state="disabled",
            command=self._solicitar_cancelamento,
        )
        self.btn_cancelar_sol.pack(side="left")

        self.lbl_feedback_sol = ctk.CTkLabel(
            frame_exec, text="", anchor="w", justify="left", wraplength=920
        )

        # Card 3: Interruptor entre Configuração do Lote e Logs
        frame_sol_inf = ctk.CTkFrame(v)
        frame_sol_inf.pack(fill="both", expand=True, padx=8, pady=(3, 8))

        barra_visao = ctk.CTkFrame(frame_sol_inf, fg_color="transparent")
        barra_visao.pack(fill="x", padx=12, pady=(6, 4))

        self.seg_sol_visao = ctk.CTkSegmentedButton(
            barra_visao,
            values=["Configuração do Lote", "Logs"],
            command=self._alternar_visao_solicitacao,
        )
        self.seg_sol_visao.set("Configuração do Lote")
        self.seg_sol_visao.pack(side="left")

        self.frame_sol_config = ctk.CTkFrame(
            frame_sol_inf, fg_color=("gray81", "gray14"), corner_radius=8
        )
        self.frame_log_sol = ctk.CTkFrame(frame_sol_inf, fg_color="transparent")
        self.txt_log = ctk.CTkTextbox(self.frame_log_sol, state="disabled")
        self.txt_log.pack(fill="both", expand=True)

        rodape_log_sol = ctk.CTkFrame(self.frame_log_sol, fg_color="transparent")
        rodape_log_sol.pack(fill="x", pady=(4, 0))
        self.lbl_modo_log_sol = self._criar_link_modo_log(rodape_log_sol)
        self.lbl_modo_log_sol.pack(side="right")

        self._construir_sol_config_conteudo(self.frame_sol_config)
        self._alternar_visao_solicitacao("Configuração do Lote")

    def _alternar_visao_solicitacao(self, escolha: str) -> None:
        self.frame_sol_config.pack_forget()
        self.frame_log_sol.pack_forget()
        if escolha == "Logs":
            self.frame_log_sol.pack(fill="both", expand=True, padx=12, pady=(0, 8))
        else:
            self.frame_sol_config.pack(fill="both", expand=True, padx=12, pady=(0, 10))

    def _texto_btn_gaveta_periodo(self) -> str:
        seta = "▾" if self._gaveta_periodo_aberta else "▸"
        dt_i = self.periodo_padrao.get("data_inicio") or ""
        dt_f = self.periodo_padrao.get("data_fim") or ""
        resumo = f" ({dt_i} - {dt_f})" if dt_i and dt_f else ""
        return f"{seta}  Período Padrão{resumo} — aplicado aos CNPJs sem alteração na linha"

    def _alternar_gaveta_periodo(self) -> None:
        self._gaveta_periodo_aberta = not self._gaveta_periodo_aberta
        self.btn_gaveta_periodo.configure(text=self._texto_btn_gaveta_periodo())
        if self._gaveta_periodo_aberta:
            self.frame_periodo.pack(fill="x", padx=10, pady=(0, 8), before=self.frame_add)
        else:
            self.frame_periodo.pack_forget()

    def _construir_sol_config_conteudo(self, v: ctk.CTkFrame) -> None:
        self.btn_gaveta_periodo = ctk.CTkButton(
            v,
            text=self._texto_btn_gaveta_periodo(),
            anchor="w",
            height=28,
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color=("gray86", "gray20"),
            hover_color=("gray80", "gray25"),
            text_color=("gray15", "gray90"),
            border_width=1,
            border_color=("gray75", "gray28"),
            corner_radius=6,
            command=self._alternar_gaveta_periodo,
        )
        self.btn_gaveta_periodo.pack(fill="x", padx=10, pady=(8, 6))

        self.frame_periodo = ctk.CTkFrame(
            v,
            fg_color=("gray90", "gray17"),
            border_width=1,
            border_color=("gray75", "gray26"),
            corner_radius=8,
        )

        topo_periodo = ctk.CTkFrame(self.frame_periodo, fg_color="transparent")
        topo_periodo.pack(fill="x", padx=12, pady=(8, 4))

        ctk.CTkLabel(
            topo_periodo,
            text="Período Padrão (aplicado a todos os CNPJs marcados sem alteração na linha)",
            font=ctk.CTkFont(size=12, weight="bold"),
        ).pack(side="left")

        self.lbl_data_limite = ctk.CTkLabel(
            topo_periodo,
            text="",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color="#f39c12",
        )
        self.lbl_data_limite.pack(side="right")

        linha_dt = ctk.CTkFrame(self.frame_periodo, fg_color="transparent")
        linha_dt.pack(fill="x", padx=12, pady=(0, 8))

        ctk.CTkLabel(linha_dt, text="Início:").pack(side="left")
        self.ent_cfg_dt_ini = ctk.CTkEntry(linha_dt, width=105)
        self.ent_cfg_dt_ini.insert(0, self.periodo_padrao.get("data_inicio") or "")
        self.ent_cfg_dt_ini.pack(side="left", padx=(4, 12))

        ctk.CTkLabel(linha_dt, text="Fim:").pack(side="left")
        self.ent_cfg_dt_fim = ctk.CTkEntry(linha_dt, width=105)
        self.ent_cfg_dt_fim.insert(0, self.periodo_padrao.get("data_fim") or "")
        self.ent_cfg_dt_fim.pack(side="left", padx=(4, 16))

        ctk.CTkLabel(linha_dt, text="Hora (se mesmo dia):").pack(side="left")
        self.ent_cfg_h_ini = ctk.CTkEntry(linha_dt, width=65)
        self.ent_cfg_h_ini.insert(0, self.periodo_padrao.get("hora_inicio") or "00:00")
        _instalar_mascara_hora(self.ent_cfg_h_ini)
        self.ent_cfg_h_ini.pack(side="left", padx=(4, 4))

        ctk.CTkLabel(linha_dt, text="às").pack(side="left")
        self.ent_cfg_h_fim = ctk.CTkEntry(linha_dt, width=65)
        self.ent_cfg_h_fim.insert(0, self.periodo_padrao.get("hora_fim") or "23:50")
        _instalar_mascara_hora(self.ent_cfg_h_fim)
        self.ent_cfg_h_fim.pack(side="left", padx=(4, 14))

        def _atualizar_horario_padrao() -> None:
            _atualizar_estado_campos_horario(
                self.ent_cfg_dt_ini,
                self.ent_cfg_dt_fim,
                self.ent_cfg_h_ini,
                self.ent_cfg_h_fim,
            )

        _instalar_mascara_data(self.ent_cfg_dt_ini, on_change=_atualizar_horario_padrao)
        _instalar_mascara_data(self.ent_cfg_dt_fim, on_change=_atualizar_horario_padrao)
        _atualizar_horario_padrao()

        ctk.CTkButton(
            linha_dt,
            text="Aplicar Padrão na Lista",
            width=165,
            fg_color="#5a6268",
            hover_color="#495057",
            command=self._aplicar_padrao_nas_linhas,
        ).pack(side="right")

        self.frame_add = ctk.CTkFrame(v, fg_color="transparent")
        self.frame_add.pack(fill="x", padx=10, pady=(4, 7))
        frame_add = self.frame_add

        ctk.CTkLabel(frame_add, text="Adicionar CNPJ avulso:").pack(side="left")
        self.ent_novo_cnpj = ctk.CTkEntry(frame_add, width=180, placeholder_text="00.000.000/0000-00")
        self.ent_novo_cnpj.pack(side="left", padx=8)
        ctk.CTkButton(frame_add, text="+ Adicionar", width=105, command=self._adicionar_cnpj).pack(side="left")
        ctk.CTkButton(
            frame_add,
            text="Importar Planilha (.xlsx)",
            width=165,
            fg_color="#1b5e20",
            hover_color="#144a18",
            command=self._importar_planilha_xlsx,
        ).pack(side="left", padx=(8, 0))

        ctk.CTkButton(
            frame_add,
            text="Atualizar Lista",
            width=115,
            height=28,
            command=self._atualizar_lista_empresas_manual,
        ).pack(side="right")

        self.var_todos = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            frame_add,
            text="Selecionar todos",
            variable=self.var_todos,
            checkbox_width=16,
            checkbox_height=16,
            corner_radius=0,
            border_width=2,
            fg_color="#6c757d",
            hover_color="#5a6268",
            command=self._alternar_todos,
        ).pack(side="right", padx=(0, 12))

        card_empresas = ctk.CTkFrame(
            v,
            fg_color=("gray90", "gray17"),
            border_width=1,
            border_color=("gray75", "gray26"),
            corner_radius=8,
        )
        card_empresas.pack(fill="both", expand=True, padx=10, pady=(2, 8))

        header_empresas = ctk.CTkFrame(card_empresas, fg_color="transparent")
        header_empresas.pack(side="top", fill="x", padx=10, pady=(6, 4))

        ctk.CTkLabel(
            header_empresas,
            text="Empresas cadastradas (SQLite)",
            font=ctk.CTkFont(size=13, weight="bold"),
        ).pack(side="left")

        self.ent_busca_empresa = ctk.CTkEntry(
            header_empresas,
            width=260,
            height=28,
            placeholder_text="Pesquisar por CNPJ ou nome...",
        )
        self.ent_busca_empresa.pack(side="right")
        self.ent_busca_empresa.bind("<KeyRelease>", self._ao_digitar_busca)

        rodape_pag = ctk.CTkFrame(card_empresas, fg_color="transparent")
        rodape_pag.pack(side="bottom", fill="x", padx=10, pady=(2, 6))

        bloco_pag = ctk.CTkFrame(rodape_pag, fg_color="transparent")
        bloco_pag.pack(side="right")

        self.lbl_paginacao = ctk.CTkLabel(
            bloco_pag,
            text="Página 1/1 (0 empresas)",
            font=ctk.CTkFont(size=12),
            text_color=("gray30", "gray75"),
        )
        self.lbl_paginacao.pack(side="left", padx=(0, 10))

        self.btn_pag_ant = ctk.CTkButton(
            bloco_pag,
            text="<",
            width=34,
            height=26,
            fg_color="#5a6268",
            hover_color="#495057",
            command=self._pagina_anterior,
        )
        self.btn_pag_ant.pack(side="left", padx=(0, 4))

        self.btn_pag_prox = ctk.CTkButton(
            bloco_pag,
            text=">",
            width=34,
            height=26,
            fg_color="#5a6268",
            hover_color="#495057",
            command=self._proxima_pagina,
        )
        self.btn_pag_prox.pack(side="left")

        self.scroll_empresas = ctk.CTkScrollableFrame(card_empresas, fg_color="transparent", height=120)
        self.scroll_empresas.pack(fill="both", expand=True, padx=4, pady=(0, 2))

    def _preservar_rascunho_empresas(self) -> None:
        for c, v in self._cfg_vars_check.items():
            if v.get():
                self._cfg_selecionados_temp.add(c)
            else:
                self._cfg_selecionados_temp.discard(c)
        for c, campos in self._cfg_campos_linha.items():
            self._cfg_rascunho_linhas[c] = {k: ent.get().strip() for k, ent in campos.items()}

    def _ao_digitar_busca(self, _event: Any = None) -> None:
        if self._busca_after_id is not None:
            self.after_cancel(self._busca_after_id)
        self._busca_after_id = self.after(150, self._aplicar_busca_empresas)

    def _aplicar_busca_empresas(self) -> None:
        self._busca_after_id = None
        self._pagina_atual = 1
        self._preservar_rascunho_empresas()
        self._recarregar_lista_empresas(consultar_banco=False)

    def _agendar_render_pagina_empresas(self) -> None:
        if self._paginacao_after_id is not None:
            try:
                self.after_cancel(self._paginacao_after_id)
            except Exception:
                pass
        self._paginacao_after_id = self.after(35, self._executar_render_pagina_empresas)

    def _executar_render_pagina_empresas(self) -> None:
        self._paginacao_after_id = None
        self._recarregar_lista_empresas(consultar_banco=False)

    def _atualizar_controles_paginacao(self, total_itens: int) -> int:
        total_paginas = max(1, (total_itens + EMPRESAS_POR_PAGINA - 1) // EMPRESAS_POR_PAGINA)
        self._pagina_atual = max(1, min(self._pagina_atual, total_paginas))
        self.lbl_paginacao.configure(
            text=f"Página {self._pagina_atual}/{total_paginas} ({total_itens} empresa(s))"
        )
        self.btn_pag_ant.configure(state="normal" if self._pagina_atual > 1 else "disabled")
        self.btn_pag_prox.configure(state="normal" if self._pagina_atual < total_paginas else "disabled")
        return total_paginas

    def _pagina_anterior(self) -> None:
        if self._pagina_atual > 1:
            self._preservar_rascunho_empresas()
            self._pagina_atual -= 1
            self._atualizar_controles_paginacao(len(self._empresas_filtradas_atual))
            self._agendar_render_pagina_empresas()

    def _proxima_pagina(self) -> None:
        total_itens = len(self._empresas_filtradas_atual)
        total_paginas = max(1, (total_itens + EMPRESAS_POR_PAGINA - 1) // EMPRESAS_POR_PAGINA)
        if self._pagina_atual < total_paginas:
            self._preservar_rascunho_empresas()
            self._pagina_atual += 1
            self._atualizar_controles_paginacao(total_itens)
            self._agendar_render_pagina_empresas()

    def _atualizar_lista_empresas_manual(self) -> None:
        self._preservar_rascunho_empresas()
        self._recarregar_lista_empresas(consultar_banco=True)

    @staticmethod
    def _filtrar_empresas(empresas: list[dict[str, Any]], termo: str) -> list[dict[str, Any]]:
        termo_limpo = termo.strip().lower()
        if not termo_limpo:
            return empresas
        termo_digitos = "".join(ch for ch in termo_limpo if ch.isdigit())
        filtradas = []
        for emp in empresas:
            razao = (emp.get("razao_social") or "").lower()
            cnpj_fmt = (emp.get("cnpj_formatado") or "").lower()
            cnpj_dig = emp.get("cnpj_digitos") or ""
            if termo_limpo in razao or termo_limpo in cnpj_fmt:
                filtradas.append(emp)
            elif termo_digitos and termo_digitos in cnpj_dig:
                filtradas.append(emp)
        return filtradas

    def _obter_ou_criar_slot_empresa(self, idx: int) -> dict[str, Any]:
        if idx < len(self._pool_linhas_empresas):
            return self._pool_linhas_empresas[idx]

        var = ctk.BooleanVar(value=False)
        linha = ctk.CTkFrame(
            self.scroll_empresas,
            fg_color=("gray95", "gray22"),
            border_width=1,
            border_color=("gray78", "gray30"),
            corner_radius=6,
        )

        chk = ctk.CTkCheckBox(
            linha,
            text="",
            variable=var,
            checkbox_width=16,
            checkbox_height=16,
            corner_radius=0,
            border_width=2,
            fg_color="#6c757d",
            hover_color="#5a6268",
        )
        chk.pack(side="left", padx=(8, 6), pady=6, fill="x", expand=True)

        bloco_per = ctk.CTkFrame(linha, fg_color="transparent")
        bloco_per.pack(side="right", padx=(4, 8), pady=4)

        ctk.CTkLabel(bloco_per, text="Início:", font=ctk.CTkFont(size=11)).pack(side="left")
        ent_di = ctk.CTkEntry(bloco_per, width=96, height=26)
        ent_di.pack(side="left", padx=(3, 4))

        ent_hi = ctk.CTkEntry(bloco_per, width=54, height=26)
        ent_hi.pack(side="left", padx=(0, 8))

        ctk.CTkLabel(bloco_per, text="Fim:", font=ctk.CTkFont(size=11)).pack(side="left")
        ent_df = ctk.CTkEntry(bloco_per, width=96, height=26)
        ent_df.pack(side="left", padx=(3, 4))

        ent_hf = ctk.CTkEntry(bloco_per, width=54, height=26)
        ent_hf.pack(side="left", padx=(0, 0))

        btn_rem = ctk.CTkButton(
            bloco_per,
            text="×",
            width=24,
            height=24,
            corner_radius=4,
            fg_color="transparent",
            hover_color="#c0392b",
            text_color=("gray35", "gray70"),
            font=ctk.CTkFont(size=13, weight="bold"),
        )
        btn_rem.pack(side="left", padx=(6, 0))

        def _atualizar_horario_slot() -> None:
            _atualizar_estado_campos_horario(ent_di, ent_df, ent_hi, ent_hf)

        _instalar_mascara_data(ent_di, on_change=_atualizar_horario_slot)
        _instalar_mascara_data(ent_df, on_change=_atualizar_horario_slot)
        _instalar_mascara_hora(ent_hi)
        _instalar_mascara_hora(ent_hf)

        slot = {
            "frame": linha,
            "var": var,
            "chk": chk,
            "ent_di": ent_di,
            "ent_hi": ent_hi,
            "ent_df": ent_df,
            "ent_hf": ent_hf,
            "btn_rem": btn_rem,
        }
        self._pool_linhas_empresas.append(slot)
        return slot

    def _recarregar_lista_empresas(self, consultar_banco: bool = True) -> None:
        if self._paginacao_after_id is not None:
            try:
                self.after_cancel(self._paginacao_after_id)
            except Exception:
                pass
            self._paginacao_after_id = None

        self._cfg_campos_linha.clear()
        self._cfg_vars_check.clear()
        self._obter_data_limite_hoje()

        if consultar_banco or self._todas_empresas_cache is None:
            self._todas_empresas_cache = self.repo.listar_empresas()
        todas_empresas = self._todas_empresas_cache

        termo_busca = self.ent_busca_empresa.get() if hasattr(self, "ent_busca_empresa") else ""
        empresas = self._filtrar_empresas(todas_empresas, termo_busca)
        self._empresas_filtradas_atual = empresas

        self._atualizar_controles_paginacao(len(empresas))

        if self._lbl_empresas_vazio is None:
            self._lbl_empresas_vazio = ctk.CTkLabel(
                self.scroll_empresas, text="", text_color="#888888"
            )

        if not todas_empresas or not empresas:
            for slot in self._pool_linhas_empresas:
                slot["frame"].pack_forget()
            msg_vazio = (
                "Nenhum CNPJ cadastrado ainda. Adicione um CNPJ acima para começar."
                if not todas_empresas
                else "Nenhuma empresa encontrada para a pesquisa informada."
            )
            self._lbl_empresas_vazio.configure(text=msg_vazio)
            self._lbl_empresas_vazio.pack(pady=24)
            return

        self._lbl_empresas_vazio.pack_forget()

        inicio = (self._pagina_atual - 1) * EMPRESAS_POR_PAGINA
        pagina_empresas = empresas[inicio : inicio + EMPRESAS_POR_PAGINA]

        padrao_dt_ini = self.ent_cfg_dt_ini.get().strip() or self.periodo_padrao["data_inicio"]
        padrao_dt_fim = self.ent_cfg_dt_fim.get().strip() or self.periodo_padrao["data_fim"]
        padrao_h_ini = self.ent_cfg_h_ini.get().strip() or (self.periodo_padrao.get("hora_inicio") or "00:00")
        padrao_h_fim = self.ent_cfg_h_fim.get().strip() or (self.periodo_padrao.get("hora_fim") or "23:50")

        for idx, emp in enumerate(pagina_empresas):
            slot = self._obter_ou_criar_slot_empresa(idx)
            cnpj_dig = emp["cnpj_digitos"]
            marcado = cnpj_dig in self._cfg_selecionados_temp
            slot["var"].set(marcado)
            self._cfg_vars_check[cnpj_dig] = slot["var"]

            nome_exib = (
                f"{emp['cnpj_formatado']} - {emp['razao_social']}"
                if emp["razao_social"]
                else emp["cnpj_formatado"]
            )
            slot["chk"].configure(text=nome_exib)

            rascunho = self._cfg_rascunho_linhas.get(cnpj_dig, {})
            for ent, valor in (
                (slot["ent_di"], rascunho.get("data_inicio", padrao_dt_ini)),
                (slot["ent_hi"], rascunho.get("hora_inicio", padrao_h_ini)),
                (slot["ent_df"], rascunho.get("data_fim", padrao_dt_fim)),
                (slot["ent_hf"], rascunho.get("hora_fim", padrao_h_fim)),
            ):
                _definir_texto_entry(ent, valor)
            _atualizar_estado_campos_horario(
                slot["ent_di"], slot["ent_df"], slot["ent_hi"], slot["ent_hf"]
            )

            slot["btn_rem"].configure(
                command=lambda c=cnpj_dig, fmt=emp["cnpj_formatado"]: self._remover_empresa_lista(
                    c, fmt
                )
            )
            self._cfg_campos_linha[cnpj_dig] = {
                "data_inicio": slot["ent_di"],
                "hora_inicio": slot["ent_hi"],
                "data_fim": slot["ent_df"],
                "hora_fim": slot["ent_hf"],
            }
            slot["frame"].pack(fill="x", padx=4, pady=3)

        for idx in range(len(pagina_empresas), len(self._pool_linhas_empresas)):
            self._pool_linhas_empresas[idx]["frame"].pack_forget()

        if consultar_banco and hasattr(self, "cmb_man_empresa"):
            self._atualizar_opcoes_empresas_manuais()

    def _obter_data_limite_hoje(self) -> date | None:
        if self._data_limite_portal is not None and self._data_limite_dia_ref == datetime.now().date():
            return self._data_limite_portal
        if self._data_limite_portal is not None:
            self._data_limite_portal = None
            self._data_limite_dia_ref = None
            if hasattr(self, "lbl_data_limite"):
                self.lbl_data_limite.configure(text="")
        return None

    def _definir_data_limite_portal(self, dl_str: str) -> None:
        try:
            dl = datetime.strptime(dl_str.strip(), "%d/%m/%Y").date()
        except ValueError:
            return
        self._data_limite_portal = dl
        self._data_limite_dia_ref = datetime.now().date()
        if hasattr(self, "lbl_data_limite"):
            self.lbl_data_limite.configure(text=f"Data limite do portal: {dl_str}")

    def _periodo_excede_limite_portal(self, dt_ini_str: str, dt_fim_str: str) -> bool:
        dl = self._obter_data_limite_hoje()
        if dl is None:
            return False
        try:
            d1 = datetime.strptime(dt_ini_str.strip(), "%d/%m/%Y").date()
            d2 = datetime.strptime(dt_fim_str.strip(), "%d/%m/%Y").date()
        except ValueError:
            return False
        return d1 > dl or d2 > dl

    def _aplicar_padrao_nas_linhas(self) -> None:
        try:
            padrao = _validar_config_periodo(
                self.ent_cfg_dt_ini.get(),
                self.ent_cfg_dt_fim.get(),
                self.ent_cfg_h_ini.get(),
                self.ent_cfg_h_fim.get(),
            )
        except ValueError as exc:
            self._exibir_feedback("sol", f"Período Padrão inválido: {exc}", "erro")
            return

        self.periodo_padrao = padrao
        if hasattr(self, "btn_gaveta_periodo"):
            self.btn_gaveta_periodo.configure(text=self._texto_btn_gaveta_periodo())
        self._cfg_rascunho_linhas.clear()
        for campos in self._cfg_campos_linha.values():
            for chave, valor in (
                ("data_inicio", padrao["data_inicio"]),
                ("hora_inicio", padrao.get("hora_inicio") or "00:00"),
                ("data_fim", padrao["data_fim"]),
                ("hora_fim", padrao.get("hora_fim") or "23:50"),
            ):
                _definir_texto_entry(campos[chave], valor)
            _atualizar_estado_campos_horario(
                campos["data_inicio"],
                campos["data_fim"],
                campos["hora_inicio"],
                campos["hora_fim"],
            )

        dl = self._obter_data_limite_hoje()
        if dl is not None and self._periodo_excede_limite_portal(
            padrao["data_inicio"], padrao["data_fim"]
        ):
            self._exibir_feedback(
                "sol",
                f"Período aplicado, mas excede a data limite do portal ({dl.strftime('%d/%m/%Y')}).",
                "erro",
            )
            return
        self._exibir_feedback("sol", "Período padrão aplicado na lista.", "sucesso")

    def _adicionar_cnpj(self) -> None:
        raw = self.ent_novo_cnpj.get().strip()
        try:
            digitos, cnpj_fmt = normalizar_cnpj(raw)
        except ValueError as exc:
            self._exibir_feedback("sol", f"CNPJ inválido: {exc}", "erro")
            return

        # Preserva marcações e edições já feitas nas linhas antes de recarregar
        self._preservar_rascunho_empresas()

        self.repo.upsert_empresa(digitos)
        self._cfg_selecionados_temp.add(digitos)
        self.ent_novo_cnpj.delete(0, "end")
        self._recarregar_lista_empresas()
        self._exibir_feedback("sol", f"CNPJ {cnpj_fmt} adicionado à lista.", "sucesso")

    def _remover_empresa_lista(self, cnpj_dig: str, cnpj_fmt: str) -> None:
        self._preservar_rascunho_empresas()
        self._cfg_selecionados_temp.discard(cnpj_dig)
        self._cfg_rascunho_linhas.pop(cnpj_dig, None)
        self.selecionados.pop(cnpj_dig, None)
        self.repo.remover_empresa(cnpj_dig)
        self._recarregar_lista_empresas()
        self._exibir_feedback("sol", f"CNPJ {cnpj_fmt} removido das empresas cadastradas.", "neutro")

    def _importar_planilha_xlsx(self) -> None:
        caminho = filedialog.askopenfilename(
            title="Selecionar planilha de empresas (.xlsx)",
            filetypes=[("Planilhas Excel", "*.xlsx"), ("Todos os arquivos", "*.*")],
        )
        if not caminho:
            return

        self._preservar_rascunho_empresas()

        try:
            total, ignoradas = importar_empresas_planilha(caminho, self.repo)
        except Exception as exc:
            logging.getLogger("RoboESocial").exception("Erro ao importar planilha '%s': %s", caminho, exc)
            msg_erro = traduzir_erro_usuario(exc, "a importação da planilha")
            self._exibir_feedback("sol", msg_erro, "erro")
            self._logar(msg_erro, etapa="IMPORTAÇÃO", nivel="ERRO")
            return

        if total == 0:
            msg = "Nenhuma empresa com CNPJ válido encontrada na planilha."
            if ignoradas:
                msg += f" ({ignoradas} linha(s) ignorada(s); detalhes no Log Dev)."
            self._exibir_feedback("sol", msg, "erro")
            self._logar(msg, etapa="IMPORTAÇÃO", nivel="AVISO")
            return

        self._recarregar_lista_empresas()

        msg = f"Planilha importada: {total} empresa(s) salva(s) na lista."
        if ignoradas:
            msg += f" ({ignoradas} linha(s) ignorada(s); detalhes no Log Dev)."
        self._exibir_feedback("sol", msg, "sucesso")
        self._logar(msg, etapa="IMPORTAÇÃO", nivel="OK")

    def _alternar_todos(self) -> None:
        marcar = self.var_todos.get()
        for emp in self._empresas_filtradas_atual:
            cnpj_dig = emp["cnpj_digitos"]
            if marcar:
                self._cfg_selecionados_temp.add(cnpj_dig)
            else:
                self._cfg_selecionados_temp.discard(cnpj_dig)
            if cnpj_dig in self._cfg_vars_check:
                self._cfg_vars_check[cnpj_dig].set(marcar)

    def _coletar_selecionados_validados(self) -> dict[str, dict[str, Any]] | None:
        try:
            periodo_padrao = _validar_config_periodo(
                self.ent_cfg_dt_ini.get(),
                self.ent_cfg_dt_fim.get(),
                self.ent_cfg_h_ini.get(),
                self.ent_cfg_h_fim.get(),
            )
        except ValueError as exc:
            self._exibir_feedback("sol", f"Período Padrão inválido: {exc}", "erro")
            return None

        self._preservar_rascunho_empresas()
        empresas_lista = self.repo.listar_empresas()
        selecionados: dict[str, dict[str, Any]] = {}

        for emp in empresas_lista:
            cnpj_dig = emp["cnpj_digitos"]
            if cnpj_dig not in self._cfg_selecionados_temp:
                continue
            campos = self._cfg_campos_linha.get(cnpj_dig)
            rascunho = self._cfg_rascunho_linhas.get(cnpj_dig)
            if campos or rascunho:
                origem = (
                    {k: ent.get() for k, ent in campos.items()}
                    if campos
                    else rascunho
                )
                try:
                    periodo_linha = _validar_config_periodo(
                        origem.get("data_inicio", periodo_padrao["data_inicio"]),
                        origem.get("data_fim", periodo_padrao["data_fim"]),
                        origem.get("hora_inicio", periodo_padrao.get("hora_inicio") or "00:00"),
                        origem.get("hora_fim", periodo_padrao.get("hora_fim") or "23:50"),
                    )
                except ValueError as exc:
                    self._exibir_feedback(
                        "sol",
                        f"Período inválido ({emp['cnpj_formatado']}): {exc}",
                        "erro",
                    )
                    return None
            else:
                periodo_linha = dict(periodo_padrao)

            dl = self._obter_data_limite_hoje()
            if dl is not None and self._periodo_excede_limite_portal(
                periodo_linha["data_inicio"], periodo_linha["data_fim"]
            ):
                self._exibir_feedback(
                    "sol",
                    f"Data inválida ({emp['cnpj_formatado']}): período excede a data limite do portal ({dl.strftime('%d/%m/%Y')}).",
                    "erro",
                )
                return None

            selecionados[cnpj_dig] = {
                "cnpj": cnpj_dig,
                "cnpj_formatado": emp["cnpj_formatado"],
                "razao_social": emp["razao_social"],
                "personalizado": periodo_linha != periodo_padrao,
                "periodo": periodo_linha,
            }

        if not selecionados:
            self._exibir_feedback("sol", "Seleção vazia: marque ao menos um CNPJ para consultar.", "erro")
            return None

        self.periodo_padrao = periodo_padrao
        self.selecionados = selecionados
        return selecionados

    # ==================================================================
    # ABA 2: DOWNLOADS (LISTA DE LOTES + RELATÓRIO NA MESMA JANELA)
    # ==================================================================
    def _montar_aba_downloads(self) -> None:
        self.view_dl_principal = ctk.CTkFrame(self.tab_downloads, fg_color="transparent")
        self.view_dl_relatorio = ctk.CTkFrame(self.tab_downloads, fg_color="transparent")

        self._construir_dl_principal()
        self._construir_dl_relatorio()

        self._mostrar_subtela_downloads(self.view_dl_principal)

    def _construir_dl_principal(self) -> None:
        v = self.view_dl_principal

        frame_dest = ctk.CTkFrame(v)
        frame_dest.pack(fill="x", padx=8, pady=(8, 6))

        ctk.CTkLabel(
            frame_dest, text="Pasta de destino dos downloads:", font=ctk.CTkFont(size=13, weight="bold")
        ).pack(anchor="w", padx=12, pady=(8, 4))

        linha_dest = ctk.CTkFrame(frame_dest, fg_color="transparent")
        linha_dest.pack(fill="x", padx=12, pady=(0, 10))

        self.ent_pasta = ctk.CTkEntry(linha_dest)
        self.ent_pasta.insert(0, str(PASTA_DOWNLOADS_PADRAO))
        self.ent_pasta.pack(side="left", fill="x", expand=True, padx=(0, 8))

        ctk.CTkButton(
            linha_dest,
            text="Abrir Pasta",
            width=120,
            fg_color="#495057",
            command=self._abrir_pasta_downloads,
        ).pack(side="right")

        ctk.CTkButton(linha_dest, text="Escolher Pasta", width=130, command=self._escolher_pasta).pack(
            side="right", padx=(0, 8)
        )

        # Card de status/progresso à esquerda + botão Atualizar Lista à direita (padrão da aba Solicitação)
        frame_dl_exec_card = ctk.CTkFrame(v)
        frame_dl_exec_card.pack(fill="x", padx=8, pady=(4, 3))

        frame_dl_exec = ctk.CTkFrame(frame_dl_exec_card, fg_color="transparent")
        frame_dl_exec.pack(fill="x", padx=12, pady=6)

        linha_dl_sup = ctk.CTkFrame(frame_dl_exec, fg_color="transparent")
        linha_dl_sup.pack(fill="x")

        bloco_dl_prog = ctk.CTkFrame(linha_dl_sup, fg_color="transparent")
        bloco_dl_prog.pack(side="left", fill="x", expand=True, padx=(0, 12))

        self.lbl_status_dl = ctk.CTkLabel(bloco_dl_prog, text="Pronto.", anchor="w")
        self.lbl_status_dl.pack(fill="x", pady=(0, 4))

        self.prog_dl = ctk.CTkProgressBar(bloco_dl_prog)
        self.prog_dl.set(0)
        self.prog_dl.pack(fill="x")

        bloco_dl_btns = ctk.CTkFrame(linha_dl_sup, fg_color="transparent")
        bloco_dl_btns.pack(side="right", anchor="s")

        self.btn_executar_dl = ctk.CTkButton(
            bloco_dl_btns,
            text="▶ Executar Consultas",
            height=34,
            font=ctk.CTkFont(size=13),
            command=self._executar_consulta_selecionada,
        )
        self.btn_executar_dl.pack(side="left", padx=(0, 8))

        self.btn_cancelar_dl = ctk.CTkButton(
            bloco_dl_btns,
            text="Cancelar",
            height=34,
            width=100,
            fg_color="#c0392b",
            state="disabled",
            command=self._solicitar_cancelamento,
        )
        self.btn_cancelar_dl.pack(side="left")

        self.lbl_feedback_dl = ctk.CTkLabel(
            frame_dl_exec, text="", anchor="w", justify="left", wraplength=920
        )

        # Card inferior com interruptor entre Lotes Registrados e Logs
        frame_lotes_card = ctk.CTkFrame(v)
        frame_lotes_card.pack(fill="both", expand=True, padx=8, pady=(3, 8))

        barra_visao = ctk.CTkFrame(frame_lotes_card, fg_color="transparent")
        barra_visao.pack(fill="x", padx=12, pady=(6, 4))

        self.seg_dl_visao = ctk.CTkSegmentedButton(
            barra_visao,
            values=["Lotes Registrados", "Logs"],
            command=self._alternar_visao_downloads,
        )
        self.seg_dl_visao.set("Lotes Registrados")
        self.seg_dl_visao.pack(side="left")

        ctk.CTkButton(
            barra_visao,
            text="Atualizar Lista",
            width=115,
            height=28,
            command=self._recarregar_cards_downloads,
        ).pack(side="right")

        self.var_apenas_pendentes = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            barra_visao,
            text="Baixar apenas pendentes",
            variable=self.var_apenas_pendentes,
            checkbox_width=16,
            checkbox_height=16,
            corner_radius=0,
            border_width=2,
            fg_color="#6c757d",
            hover_color="#5a6268",
        ).pack(side="right", padx=(0, 12))

        self.frame_dl_lotes_wrap = ctk.CTkFrame(frame_lotes_card, fg_color="transparent")
        self.frame_dl_lotes_wrap.pack(fill="both", expand=True, padx=12, pady=(0, 10))

        self.btn_gaveta_manual = ctk.CTkButton(
            self.frame_dl_lotes_wrap,
            text="▸  Cadastrar Lote Manual para Consulta (pedidos feitos no portal)",
            anchor="w",
            height=28,
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color=("gray86", "gray20"),
            hover_color=("gray80", "gray25"),
            text_color=("gray15", "gray90"),
            border_width=1,
            border_color=("gray75", "gray28"),
            corner_radius=6,
            command=self._alternar_gaveta_manual,
        )
        self.btn_gaveta_manual.pack(fill="x", pady=(2, 6))

        self.frame_gaveta_manual = ctk.CTkFrame(
            self.frame_dl_lotes_wrap,
            fg_color=("gray84", "gray15"),
            border_width=1,
            border_color=("gray75", "gray28"),
            corner_radius=6,
        )
        self._construir_conteudo_gaveta_manual(self.frame_gaveta_manual)

        self.scroll_lotes = ctk.CTkScrollableFrame(
            self.frame_dl_lotes_wrap,
            fg_color=("gray81", "gray14"),
            corner_radius=8,
        )
        self.scroll_lotes.pack(fill="both", expand=True)

        self.frame_log_dl = ctk.CTkFrame(frame_lotes_card, fg_color="transparent")
        self.txt_log_dl = ctk.CTkTextbox(self.frame_log_dl, state="disabled")
        self.txt_log_dl.pack(fill="both", expand=True)

        rodape_log_dl = ctk.CTkFrame(self.frame_log_dl, fg_color="transparent")
        rodape_log_dl.pack(fill="x", pady=(4, 0))
        self.lbl_modo_log_dl = self._criar_link_modo_log(rodape_log_dl)
        self.lbl_modo_log_dl.pack(side="right")

    def _alternar_visao_downloads(self, escolha: str) -> None:
        self.frame_dl_lotes_wrap.pack_forget()
        self.frame_log_dl.pack_forget()
        if escolha == "Logs":
            self.frame_log_dl.pack(fill="both", expand=True, padx=12, pady=(0, 8))
        else:
            self.frame_dl_lotes_wrap.pack(fill="both", expand=True, padx=12, pady=(0, 10))

    def _construir_conteudo_gaveta_manual(self, parent: ctk.CTkFrame) -> None:
        linha_emp = ctk.CTkFrame(parent, fg_color="transparent")
        linha_emp.pack(fill="x", padx=10, pady=(8, 4))

        ctk.CTkLabel(linha_emp, text="Empresa:", font=ctk.CTkFont(size=12, weight="bold")).pack(
            side="left", padx=(0, 6)
        )
        self.ent_man_busca_emp = ctk.CTkEntry(
            linha_emp, width=180, height=26, placeholder_text="Filtrar CNPJ/nome..."
        )
        self.ent_man_busca_emp.pack(side="left", padx=(0, 6))
        self.ent_man_busca_emp.bind("<KeyRelease>", lambda _e: self._atualizar_opcoes_empresas_manuais())

        self.cmb_man_empresa = ctk.CTkComboBox(
            linha_emp, values=["Nenhuma empresa cadastrada"], state="readonly", height=26
        )
        self.cmb_man_empresa.pack(side="left", fill="x", expand=True)

        linha_per = ctk.CTkFrame(parent, fg_color="transparent")
        linha_per.pack(fill="x", padx=10, pady=4)

        hoje = datetime.now().strftime("%d/%m/%Y")
        ctk.CTkLabel(linha_per, text="Início:", font=ctk.CTkFont(size=11)).pack(side="left")
        self.ent_man_dt_ini = ctk.CTkEntry(linha_per, width=96, height=26)
        self.ent_man_dt_ini.insert(0, hoje)
        self.ent_man_dt_ini.pack(side="left", padx=(3, 4))

        self.ent_man_h_ini = ctk.CTkEntry(linha_per, width=54, height=26)
        self.ent_man_h_ini.insert(0, "00:00")
        self.ent_man_h_ini.pack(side="left", padx=(0, 8))

        ctk.CTkLabel(linha_per, text="Fim:", font=ctk.CTkFont(size=11)).pack(side="left")
        self.ent_man_dt_fim = ctk.CTkEntry(linha_per, width=96, height=26)
        self.ent_man_dt_fim.insert(0, hoje)
        self.ent_man_dt_fim.pack(side="left", padx=(3, 4))

        self.ent_man_h_fim = ctk.CTkEntry(linha_per, width=54, height=26)
        self.ent_man_h_fim.insert(0, "23:50")
        self.ent_man_h_fim.pack(side="left", padx=(0, 12))

        ctk.CTkLabel(linha_per, text="Solicitado de (opc.):", font=ctk.CTkFont(size=11)).pack(
            side="left"
        )
        self.ent_man_dt_sol_ini = ctk.CTkEntry(linha_per, width=94, height=26)
        self.ent_man_dt_sol_ini.insert(0, "__/__/____")
        self.ent_man_dt_sol_ini.pack(side="left", padx=(4, 6))

        ctk.CTkLabel(linha_per, text="até:", font=ctk.CTkFont(size=11)).pack(side="left")
        self.ent_man_dt_sol_fim = ctk.CTkEntry(linha_per, width=94, height=26)
        self.ent_man_dt_sol_fim.insert(0, "__/__/____")
        self.ent_man_dt_sol_fim.pack(side="left", padx=(4, 8))

        ctk.CTkButton(
            linha_per,
            text="+ Adicionar",
            width=96,
            height=26,
            command=self._adicionar_item_lote_manual,
        ).pack(side="right")

        _atualizar_hor_man = lambda: _atualizar_estado_campos_horario(
            self.ent_man_dt_ini, self.ent_man_dt_fim, self.ent_man_h_ini, self.ent_man_h_fim
        )
        _instalar_mascara_data(self.ent_man_dt_ini, on_change=_atualizar_hor_man)
        _instalar_mascara_data(self.ent_man_dt_fim, on_change=_atualizar_hor_man)
        _instalar_mascara_hora(self.ent_man_h_ini)
        _instalar_mascara_hora(self.ent_man_h_fim)
        _instalar_mascara_data(self.ent_man_dt_sol_ini)
        _instalar_mascara_data(self.ent_man_dt_sol_fim)
        _atualizar_hor_man()

        self.txt_man_itens = ctk.CTkTextbox(parent, height=58, state="disabled")
        self.txt_man_itens.pack(fill="x", padx=10, pady=(2, 6))

        rodape_man = ctk.CTkFrame(parent, fg_color="transparent")
        rodape_man.pack(fill="x", padx=10, pady=(0, 8))

        self.lbl_man_resumo = ctk.CTkLabel(
            rodape_man,
            text="0 item(ns) no lote manual.",
            font=ctk.CTkFont(size=11),
            text_color=("gray30", "gray75"),
        )
        self.lbl_man_resumo.pack(side="left")

        ctk.CTkButton(
            rodape_man,
            text="Salvar Lote para Consulta",
            width=185,
            height=26,
            fg_color="#1b5e20",
            hover_color="#144a18",
            command=self._salvar_lote_manual,
        ).pack(side="right")

        ctk.CTkButton(
            rodape_man,
            text="Limpar",
            width=80,
            height=26,
            fg_color="#5a6268",
            hover_color="#495057",
            command=self._limpar_rascunho_lote_manual,
        ).pack(side="right", padx=(0, 8))

        self._atualizar_opcoes_empresas_manuais()
        self._atualizar_lista_rascunho_manual()

    def _alternar_gaveta_manual(self) -> None:
        self._gaveta_manual_aberta = not self._gaveta_manual_aberta
        if self._gaveta_manual_aberta:
            self._atualizar_opcoes_empresas_manuais()
            self.btn_gaveta_manual.configure(
                text="▾  Cadastrar Lote Manual para Consulta (pedidos feitos no portal)"
            )
            self.scroll_lotes.pack_forget()
            self.frame_gaveta_manual.pack(fill="x", pady=(0, 8))
            self.scroll_lotes.pack(fill="both", expand=True)
        else:
            self.btn_gaveta_manual.configure(
                text="▸  Cadastrar Lote Manual para Consulta (pedidos feitos no portal)"
            )
            self.frame_gaveta_manual.pack_forget()

    def _atualizar_opcoes_empresas_manuais(self) -> None:
        todas = (
            self._todas_empresas_cache
            if self._todas_empresas_cache is not None
            else self.repo.listar_empresas()
        )
        termo = self.ent_man_busca_emp.get() if hasattr(self, "ent_man_busca_emp") else ""
        filtradas = self._filtrar_empresas(todas, termo)

        self._manual_mapa_empresas.clear()
        opcoes: list[str] = []
        for emp in filtradas:
            rotulo = (
                f"{emp['cnpj_formatado']} - {emp['razao_social']}"
                if emp.get("razao_social")
                else emp["cnpj_formatado"]
            )
            self._manual_mapa_empresas[rotulo] = emp
            opcoes.append(rotulo)

        if not opcoes:
            self.cmb_man_empresa.configure(values=["Nenhuma empresa encontrada"])
            self.cmb_man_empresa.set("Nenhuma empresa encontrada")
            return

        atual = self.cmb_man_empresa.get()
        self.cmb_man_empresa.configure(values=opcoes)
        if atual in self._manual_mapa_empresas:
            self.cmb_man_empresa.set(atual)
        else:
            self.cmb_man_empresa.set(opcoes[0])

    @staticmethod
    def _ler_data_opcional_mascara(raw: str, rotulo: str) -> str:
        txt = str(raw or "").strip()
        if not txt or txt == "__/__/____":
            return ""
        if "_" in txt:
            raise ValueError(f"{rotulo} incompleta. Preencha DD/MM/AAAA ou deixe vazia.")
        return _validar_data_br(txt)

    def _adicionar_item_lote_manual(self) -> None:
        rotulo = self.cmb_man_empresa.get()
        emp = self._manual_mapa_empresas.get(rotulo)
        if not emp:
            self._exibir_feedback("dl", "Selecione uma empresa cadastrada válida.", "erro")
            return

        try:
            periodo = _validar_config_periodo(
                self.ent_man_dt_ini.get(),
                self.ent_man_dt_fim.get(),
                self.ent_man_h_ini.get(),
                self.ent_man_h_fim.get(),
            )
        except ValueError as exc:
            self._exibir_feedback("dl", f"Período inválido: {exc}", "erro")
            return

        try:
            dt_sol_ini = self._ler_data_opcional_mascara(
                self.ent_man_dt_sol_ini.get(), "Data inicial da solicitação"
            )
            dt_sol_fim = self._ler_data_opcional_mascara(
                self.ent_man_dt_sol_fim.get(), "Data final da solicitação"
            )
            if dt_sol_ini and dt_sol_fim:
                if datetime.strptime(dt_sol_fim, "%d/%m/%Y") < datetime.strptime(
                    dt_sol_ini, "%d/%m/%Y"
                ):
                    raise ValueError("A data final da solicitação não pode ser anterior à inicial.")
        except ValueError as exc:
            self._exibir_feedback("dl", f"Período da solicitação inválido: {exc}", "erro")
            return

        subperiodos = _dividir_periodo_por_mes(periodo)
        self._manual_itens_rascunho.append({
            "cnpj": emp["cnpj_digitos"],
            "cnpj_formatado": emp["cnpj_formatado"],
            "razao_social": emp.get("razao_social") or "",
            "data_inicio": periodo["data_inicio"],
            "hora_inicio": periodo.get("hora_inicio"),
            "data_fim": periodo["data_fim"],
            "hora_fim": periodo.get("hora_fim"),
            "data_solicitacao": dt_sol_ini,
            "data_solicitacao_fim": dt_sol_fim,
            "qtd_subperiodos": len(subperiodos),
        })
        self._atualizar_lista_rascunho_manual()
        self._exibir_feedback("dl", "", "neutro")

    def _atualizar_lista_rascunho_manual(self) -> None:
        linhas: list[str] = []
        total_sub = 0
        for idx, it in enumerate(self._manual_itens_rascunho, start=1):
            qtd_sub = int(it.get("qtd_subperiodos") or 1)
            total_sub += qtd_sub
            per = f"{it['data_inicio']} a {it['data_fim']}"
            if it.get("hora_inicio"):
                per += f" ({it['hora_inicio']}-{it['hora_fim']})"
            elif qtd_sub > 1:
                per += f" ({qtd_sub} meses)"
            dt_s_i = it.get("data_solicitacao") or ""
            dt_s_f = it.get("data_solicitacao_fim") or ""
            if dt_s_i and dt_s_f:
                extra_sol = f" | Solicitado: {dt_s_i} a {dt_s_f}"
            elif dt_s_i:
                extra_sol = f" | Solicitado a partir de: {dt_s_i}"
            elif dt_s_f:
                extra_sol = f" | Solicitado até: {dt_s_f}"
            else:
                extra_sol = ""
            linhas.append(f"{idx}. {it['cnpj_formatado']} | {per}{extra_sol}")

        self.txt_man_itens.configure(state="normal")
        self.txt_man_itens.delete("1.0", "end")
        if linhas:
            self.txt_man_itens.insert("end", "\n".join(linhas))
        self.txt_man_itens.configure(state="disabled")
        self.lbl_man_resumo.configure(
            text=f"{len(self._manual_itens_rascunho)} item(ns) ({total_sub} consulta(s) mensais no lote)."
        )

    def _limpar_rascunho_lote_manual(self) -> None:
        self._manual_itens_rascunho.clear()
        self._atualizar_lista_rascunho_manual()

    def _salvar_lote_manual(self) -> None:
        if not self._manual_itens_rascunho:
            self._exibir_feedback("dl", "Adicione ao menos um item antes de salvar o lote manual.", "erro")
            return

        certificado = (
            self.ent_certificado.get().strip()
            if hasattr(self, "ent_certificado") and self.ent_certificado.get().strip()
            else CERTIFICADO_PADRAO
        )
        itens_expandidos: list[dict[str, Any]] = []
        for it in self._manual_itens_rascunho:
            for sub_per in _dividir_periodo_por_mes(it):
                itens_expandidos.append({
                    "cnpj": it["cnpj"],
                    "razao_social": it.get("razao_social") or "",
                    "data_inicio": sub_per["data_inicio"],
                    "hora_inicio": sub_per.get("hora_inicio"),
                    "data_fim": sub_per["data_fim"],
                    "hora_fim": sub_per.get("hora_fim"),
                    "data_solicitacao": it.get("data_solicitacao") or "",
                    "data_solicitacao_fim": it.get("data_solicitacao_fim") or "",
                    "status": "Solicitado",
                    "detalhe_status": "Lote manual cadastrado para consulta.",
                    "pedido_existente": 1,
                })

        lote_id = self.repo.criar_lote(
            certificado=certificado,
            itens=itens_expandidos,
        )
        qtd = len(itens_expandidos)
        self._limpar_rascunho_lote_manual()
        if self._gaveta_manual_aberta:
            self._alternar_gaveta_manual()
        self._lote_selecionado_id = lote_id
        self._recarregar_cards_downloads()
        msg = f"Lote manual #{lote_id} cadastrado para consulta ({qtd} período(s))."
        self._logar(msg, etapa="CONSULTA", nivel="OK")
        self._exibir_feedback("dl", msg, "sucesso")

    def _construir_dl_relatorio(self) -> None:
        v = self.view_dl_relatorio

        topo = ctk.CTkFrame(v, fg_color="transparent")
        topo.pack(fill="x", padx=8, pady=(6, 4))
        ctk.CTkButton(
            topo,
            text="← Voltar aos Lotes",
            width=140,
            fg_color="#6c757d",
            command=lambda: self._mostrar_subtela_downloads(self.view_dl_principal),
        ).pack(side="left")
        self.lbl_rel_titulo = ctk.CTkLabel(
            topo, text="Relatório do Lote", font=ctk.CTkFont(size=15, weight="bold")
        )
        self.lbl_rel_titulo.pack(side="left", padx=12)

        cab = ctk.CTkFrame(v)
        cab.pack(fill="x", padx=8, pady=6)
        self.lbl_rel_sub = ctk.CTkLabel(cab, text="", anchor="w", justify="left")
        self.lbl_rel_sub.pack(fill="x", padx=12, pady=8)

        rodape_rel_pag = ctk.CTkFrame(v, fg_color="transparent")
        rodape_rel_pag.pack(side="bottom", fill="x", padx=12, pady=(2, 8))

        bloco_rel_pag = ctk.CTkFrame(rodape_rel_pag, fg_color="transparent")
        bloco_rel_pag.pack(side="right")

        self.lbl_rel_paginacao = ctk.CTkLabel(
            bloco_rel_pag,
            text="Página 1/1 (0 período(s))",
            font=ctk.CTkFont(size=12),
            text_color=("gray30", "gray75"),
        )
        self.lbl_rel_paginacao.pack(side="left", padx=(0, 10))

        self.btn_rel_pag_ant = ctk.CTkButton(
            bloco_rel_pag,
            text="<",
            width=34,
            height=26,
            fg_color="#5a6268",
            hover_color="#495057",
            command=self._relatorio_pagina_anterior,
        )
        self.btn_rel_pag_ant.pack(side="left", padx=(0, 4))

        self.btn_rel_pag_prox = ctk.CTkButton(
            bloco_rel_pag,
            text=">",
            width=34,
            height=26,
            fg_color="#5a6268",
            hover_color="#495057",
            command=self._relatorio_proxima_pagina,
        )
        self.btn_rel_pag_prox.pack(side="left")

        self.scroll_relatorio = ctk.CTkScrollableFrame(
            v,
            label_text="Status por Empresa / Solicitação",
            fg_color=("gray81", "gray14"),
        )
        self.scroll_relatorio.pack(fill="both", expand=True, padx=8, pady=(2, 4))

    def _escolher_pasta(self) -> None:
        escolhida = filedialog.askdirectory(initialdir=self.ent_pasta.get().strip() or str(ROOT_DIR))
        if escolhida:
            self.ent_pasta.delete(0, "end")
            self.ent_pasta.insert(0, escolhida)

    def _abrir_pasta_downloads(self) -> None:
        pasta_texto = self.ent_pasta.get().strip()
        if not pasta_texto:
            self._exibir_feedback(
                "dl", "Pasta inválida: informe a pasta de destino dos downloads.", "erro"
            )
            return

        caminho = Path(pasta_texto)
        if not caminho.exists() or not caminho.is_dir():
            self._exibir_feedback(
                "dl", f"A pasta selecionada não existe: {caminho}", "erro"
            )
            return

        try:
            if sys.platform.startswith("win"):
                os.startfile(str(caminho))
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(caminho)])
            else:
                subprocess.Popen(["xdg-open", str(caminho)])
        except OSError as exc:
            self._exibir_feedback(
                "dl", f"Não foi possível abrir a pasta: {exc}", "erro"
            )

    def _obter_ou_criar_card_lote(self, idx: int) -> dict[str, Any]:
        if idx < len(self._pool_cards_lotes):
            return self._pool_cards_lotes[idx]

        card = ctk.CTkFrame(
            self.scroll_lotes,
            fg_color=("gray95", "gray22"),
            border_width=1,
            border_color=("gray78", "gray30"),
            corner_radius=8,
        )

        esq = ctk.CTkFrame(card, fg_color="transparent")
        esq.pack(side="left", fill="both", expand=True, padx=12, pady=8)

        lbl_titulo = ctk.CTkLabel(
            esq, text="", font=ctk.CTkFont(size=13, weight="bold"), anchor="w"
        )
        lbl_titulo.pack(fill="x")

        lbl_resumo = ctk.CTkLabel(esq, text="", justify="left", anchor="w")
        lbl_resumo.pack(fill="x", pady=(2, 0))

        dir_btns = ctk.CTkFrame(card, fg_color="transparent")
        dir_btns.pack(side="right", padx=12, pady=8)

        col_btns = ctk.CTkFrame(dir_btns, fg_color="transparent")
        col_btns.pack(side="left")

        btn_sel = ctk.CTkButton(col_btns, text="Selecionar", width=140)
        btn_sel.pack(pady=(0, 4))

        btn_rel = ctk.CTkButton(
            col_btns,
            text="Ver Relatório",
            width=140,
            fg_color="#495057",
        )
        btn_rel.pack()

        btn_excluir = ctk.CTkButton(
            dir_btns,
            text="",
            image=self._icone_lixeira,
            width=28,
            height=28,
            corner_radius=6,
            fg_color="transparent",
            hover_color="#c0392b",
        )
        btn_excluir.pack(side="left", padx=(8, 0))

        slot = {
            "card": card,
            "lbl_titulo": lbl_titulo,
            "lbl_resumo": lbl_resumo,
            "btn_sel": btn_sel,
            "btn_rel": btn_rel,
            "btn_excluir": btn_excluir,
        }
        self._pool_cards_lotes.append(slot)
        return slot

    def _recarregar_cards_downloads(self) -> None:
        self._dl_cards_lotes.clear()

        self.repo.expirar_lotes_antigos(DIAS_EXPIRACAO_LOTE)
        self.repo.atualizar_estimativa_disponibilidade(24)
        lotes = self.repo.listar_lotes_resumo()
        hoje = datetime.now().date()
        dias_por_lote: dict[int, int] = {}
        lotes_validos: set[int] = set()
        for l in lotes:
            try:
                dt_lote = datetime.strptime(str(l["criado_em"])[:10], "%Y-%m-%d").date()
                dias = (hoje - dt_lote).days
            except ValueError:
                dias = 0
            dias_por_lote[l["id"]] = dias
            total_itens = l["total_itens"] or 0
            total_consultaveis = l.get("total_consultaveis") or 0
            total_baixados = l.get("total_baixados") or 0
            sem_itens_consultaveis = total_itens == 0 or (
                total_consultaveis == 0 and total_baixados == 0
            )
            if not sem_itens_consultaveis and dias < DIAS_EXPIRACAO_LOTE:
                lotes_validos.add(l["id"])

        self._lotes_selecionados_ids &= lotes_validos

        if self._lbl_lotes_vazio is None:
            self._lbl_lotes_vazio = ctk.CTkLabel(
                self.scroll_lotes,
                text="Nenhum lote registrado ainda. Execute uma solicitação na aba 'Solicitação'.",
                text_color="#888888",
            )

        if not lotes:
            for slot in self._pool_cards_lotes:
                slot["card"].pack_forget()
            self._lbl_lotes_vazio.pack(pady=30)
            return

        self._lbl_lotes_vazio.pack_forget()

        for idx, lote in enumerate(lotes):
            slot = self._obter_ou_criar_card_lote(idx)
            lid = lote["id"]
            titulo = f"Lote #{lid}  |  {lote['criado_em']}  |  {lote['total_itens']} consulta(s)"
            resumo = (
                f"Baixados: {lote['total_baixados']}  |  Pendentes/Outros: {lote['total_pendentes']}  |  "
                f"Erros: {lote['total_erros']}\n"
                f"Última consulta: {lote['ultima_consulta_em'] or 'Nunca consultado'}"
            )
            slot["lbl_titulo"].configure(text=titulo)
            slot["lbl_resumo"].configure(text=resumo)

            dias_lote = dias_por_lote.get(lid, 0)
            expirado = dias_lote >= DIAS_EXPIRACAO_LOTE
            total_itens = lote["total_itens"] or 0
            total_consultaveis = lote.get("total_consultaveis") or 0
            total_baixados = lote.get("total_baixados") or 0
            sem_itens_consultaveis = total_itens == 0 or (
                total_consultaveis == 0 and total_baixados == 0
            )
            so_erros = total_itens > 0 and (lote["total_erros"] or 0) >= total_itens and total_consultaveis == 0
            bloqueado = expirado or sem_itens_consultaveis
            if expirado:
                texto_btn = "Expirado (8+ dias)"
            elif so_erros:
                texto_btn = "Somente Erros"
            elif sem_itens_consultaveis:
                texto_btn = "Finalizado"
            else:
                texto_btn = "Selecionar"

            slot["btn_sel"].configure(
                text=texto_btn,
                state="disabled" if bloqueado else "normal",
                command=lambda lote_id=lid: self._selecionar_lote(lote_id),
            )
            slot["btn_rel"].configure(command=lambda l=lote: self._abrir_relatorio_lote(l))
            slot["btn_excluir"].configure(
                state="disabled" if self.em_execucao else "normal",
                command=lambda lote_id=lid: self._excluir_lote(lote_id),
            )
            slot["card"].pack(fill="x", padx=4, pady=5)

            if not bloqueado:
                self._dl_cards_lotes[lid] = (slot["card"], slot["btn_sel"])

        for idx in range(len(lotes), len(self._pool_cards_lotes)):
            self._pool_cards_lotes[idx]["card"].pack_forget()

        self._atualizar_destaque_lotes()

    def _selecionar_lote(self, lote_id: int) -> None:
        if lote_id in self._lotes_selecionados_ids:
            self._lotes_selecionados_ids.remove(lote_id)
        else:
            self._lotes_selecionados_ids.add(lote_id)
        self._atualizar_destaque_lotes()

    def _excluir_lote(self, lote_id: int) -> None:
        if self.em_execucao:
            self._exibir_feedback(
                "dl", "Aguarde o término da execução atual antes de excluir um lote.", "erro"
            )
            return
        if not messagebox.askyesno(
            "Excluir Lote",
            f"Deseja realmente excluir o Lote #{lote_id} da lista?",
            parent=self,
        ):
            return
        self._lotes_selecionados_ids.discard(lote_id)
        removido = self.repo.remover_lote(lote_id)
        self._recarregar_cards_downloads()
        if removido:
            self._exibir_feedback("dl", f"Lote #{lote_id} excluído da lista.", "neutro")

    def _atualizar_destaque_lotes(self) -> None:
        cor_padrao = ctk.ThemeManager.theme["CTkButton"]["fg_color"]
        hover_padrao = ctk.ThemeManager.theme["CTkButton"]["hover_color"]
        for lid, (card, btn_sel) in self._dl_cards_lotes.items():
            selecionado = lid in self._lotes_selecionados_ids
            if selecionado:
                card.configure(border_width=2, border_color="#3b8ed0", fg_color=("gray82", "#1a2636"))
                btn_sel.configure(
                    text="Selecionado ✓",
                    fg_color="#144870",
                    hover_color="#0f3757",
                )
            else:
                card.configure(
                    border_width=1,
                    border_color=("gray78", "gray30"),
                    fg_color=("gray95", "gray22"),
                )
                btn_sel.configure(
                    text="Selecionar",
                    fg_color=cor_padrao,
                    hover_color=hover_padrao,
                )

    def _executar_consulta_selecionada(self) -> None:
        if not self._lotes_selecionados_ids:
            self._exibir_feedback(
                "dl", "Selecione ao menos um lote na lista antes de executar a consulta.", "erro"
            )
            return
        self._iniciar_consulta_lotes(sorted(self._lotes_selecionados_ids))

    def _cancelar_render_relatorio(self) -> None:
        self._relatorio_render_id += 1
        for attr in ("_relatorio_after_id", "_relatorio_paginacao_after_id"):
            after_id = getattr(self, attr, None)
            if after_id is not None:
                try:
                    self.after_cancel(after_id)
                except Exception:
                    pass
                setattr(self, attr, None)

    def _atualizar_controles_paginacao_relatorio(self, total_itens: int) -> int:
        total_paginas = max(1, (total_itens + EMPRESAS_POR_PAGINA - 1) // EMPRESAS_POR_PAGINA)
        self._relatorio_pagina_atual = max(1, min(self._relatorio_pagina_atual, total_paginas))
        self.lbl_rel_paginacao.configure(
            text=f"Página {self._relatorio_pagina_atual}/{total_paginas} ({total_itens} período(s))"
        )
        self.btn_rel_pag_ant.configure(
            state="normal" if self._relatorio_pagina_atual > 1 else "disabled"
        )
        self.btn_rel_pag_prox.configure(
            state="normal" if self._relatorio_pagina_atual < total_paginas else "disabled"
        )
        return total_paginas

    def _agendar_render_pagina_relatorio(self) -> None:
        if self._relatorio_paginacao_after_id is not None:
            try:
                self.after_cancel(self._relatorio_paginacao_after_id)
            except Exception:
                pass
        self._relatorio_paginacao_after_id = self.after(35, self._executar_render_pagina_relatorio)

    def _executar_render_pagina_relatorio(self) -> None:
        self._relatorio_paginacao_after_id = None
        self._renderizar_pagina_relatorio()

    def _relatorio_pagina_anterior(self) -> None:
        if self._relatorio_pagina_atual > 1:
            self._relatorio_pagina_atual -= 1
            self._atualizar_controles_paginacao_relatorio(len(self._relatorio_itens_cache))
            self._agendar_render_pagina_relatorio()

    def _relatorio_proxima_pagina(self) -> None:
        total_itens = len(self._relatorio_itens_cache)
        total_paginas = max(1, (total_itens + EMPRESAS_POR_PAGINA - 1) // EMPRESAS_POR_PAGINA)
        if self._relatorio_pagina_atual < total_paginas:
            self._relatorio_pagina_atual += 1
            self._atualizar_controles_paginacao_relatorio(total_itens)
            self._agendar_render_pagina_relatorio()

    def _renderizar_pagina_relatorio(self) -> None:
        for widget in self.scroll_relatorio.winfo_children():
            widget.destroy()

        canvas = getattr(self.scroll_relatorio, "_parent_canvas", None)
        if canvas is not None:
            try:
                canvas.yview_moveto(0)
            except Exception:
                pass

        total_itens = len(self._relatorio_itens_cache)
        self._atualizar_controles_paginacao_relatorio(total_itens)
        if not total_itens:
            ctk.CTkLabel(
                self.scroll_relatorio,
                text="Nenhum período registrado neste lote.",
                text_color="#888888",
            ).pack(pady=24)
            return

        inicio = (self._relatorio_pagina_atual - 1) * EMPRESAS_POR_PAGINA
        pagina_itens = self._relatorio_itens_cache[inicio : inicio + EMPRESAS_POR_PAGINA]
        grupos = _agrupar_itens_relatorio_por_empresa(pagina_itens)

        for grupo in grupos:
            card = ctk.CTkFrame(
                self.scroll_relatorio,
                fg_color=("gray90", "gray17"),
                border_width=1,
                border_color=("gray75", "gray26"),
                corner_radius=8,
            )
            card.pack(fill="x", padx=6, pady=6)

            cab_emp = ctk.CTkFrame(card, fg_color=("gray84", "gray21"), corner_radius=6)
            cab_emp.pack(fill="x", padx=10, pady=(10, 8))

            titulo_emp = (
                f"{grupo['razao_social']} ({grupo['cnpj_formatado']})"
                if grupo["razao_social"]
                else grupo["cnpj_formatado"]
            )
            ctk.CTkLabel(
                cab_emp, text=titulo_emp, font=ctk.CTkFont(size=13, weight="bold")
            ).pack(side="left", padx=10, pady=6)
            ctk.CTkLabel(
                cab_emp,
                text=f"{len(grupo['itens'])} período(s)",
                font=ctk.CTkFont(size=11),
                text_color=("gray35", "gray75"),
            ).pack(side="right", padx=10, pady=6)

            total_grupo = len(grupo["itens"])
            for idx_it, it in enumerate(grupo["itens"]):
                self._renderizar_item_relatorio(card, it, idx_it == total_grupo - 1)

    def _renderizar_item_relatorio(
        self, card: ctk.CTkFrame, it: dict[str, Any], ultimo: bool
    ) -> None:
        pad_b = 10 if ultimo else 6
        bloco_per = ctk.CTkFrame(
            card,
            fg_color=("gray95", "gray22"),
            border_width=1,
            border_color=("gray78", "gray30"),
            corner_radius=6,
        )
        bloco_per.pack(fill="x", padx=12, pady=(0, pad_b))

        topo = ctk.CTkFrame(bloco_per, fg_color="transparent")
        topo.pack(fill="x", padx=8, pady=(5, 2))

        periodo_txt = f"{it['data_inicio']} - {it['data_fim']}"
        if it.get("hora_inicio"):
            periodo_txt += f" ({it['hora_inicio']} - {it['hora_fim']})"

        pedido_txt = it["numero_solicitacao"] or "—"
        ctk.CTkLabel(
            topo,
            text=f"Período: {periodo_txt}   |   Pedido: {pedido_txt}",
            font=ctk.CTkFont(size=12, weight="bold"),
        ).pack(side="left")

        bloco_tags = ctk.CTkFrame(topo, fg_color="transparent")
        bloco_tags.pack(side="right")

        ctk.CTkLabel(
            bloco_tags,
            text=it["status"],
            text_color="white",
            fg_color=_cor_status(it["status"]),
            font=ctk.CTkFont(size=11),
            height=22,
            corner_radius=5,
            padx=8,
            pady=1,
        ).pack(side="left")

        tem_arquivo = bool(str(it.get("arquivo_baixado") or "").strip())
        if tem_arquivo and it["status"] != "Baixado":
            ctk.CTkLabel(
                bloco_tags,
                text="Baixado",
                text_color="white",
                fg_color="#2e8b57",
                font=ctk.CTkFont(size=11),
                height=22,
                corner_radius=5,
                padx=8,
                pady=1,
            ).pack(side="left", padx=(5, 0))

        extras: list[str] = []
        if it.get("detalhe_status"):
            extras.append(f"Detalhe: {it['detalhe_status']}")
        if it.get("arquivo_baixado"):
            extras.append(f"Arquivo: {it['arquivo_baixado']}")
        if extras:
            ctk.CTkLabel(bloco_per, text="\n".join(extras), justify="left", anchor="w").pack(
                fill="x", padx=8, pady=(0, 6)
            )

    def _abrir_relatorio_lote(self, lote: dict[str, Any]) -> None:
        self._cancelar_render_relatorio()

        self.lbl_rel_titulo.configure(text=f"Relatório do Lote #{lote['id']}")
        self.lbl_rel_sub.configure(
            text=(
                f"Criado em: {lote['criado_em']}   |   "
                f"Última consulta: {lote['ultima_consulta_em'] or 'Nunca consultado'}\n"
                f"Certificado: {lote['certificado']}"
            )
        )

        self.repo.expirar_lotes_antigos(DIAS_EXPIRACAO_LOTE)
        self.repo.atualizar_estimativa_disponibilidade(24)
        itens = self.repo.obter_itens_lote(lote["id"])
        grupos_ordenados = _agrupar_itens_relatorio_por_empresa(itens)
        self._relatorio_itens_cache = [
            it for grupo in grupos_ordenados for it in grupo["itens"]
        ]
        self._relatorio_pagina_atual = 1

        self._mostrar_subtela_downloads(self.view_dl_relatorio)
        self._renderizar_pagina_relatorio()

    # ==================================================================
    # EXECUÇÃO ASSÍNCRONA (THREAD) + LOG THREAD-SAFE + FECHAMENTO SEGURO
    # ==================================================================
    def _agendar_ui(self, fn: Any) -> None:
        """Agenda atualização na thread da UI ignorando chamadas após o fechamento da janela."""
        if self._fechando:
            return
        try:
            self.after(0, lambda: None if self._fechando else fn())
        except (TclError, RuntimeError):
            pass

    def _ao_fechar_janela(self) -> None:
        """Sinaliza cancelamento e encerra o Chrome da automação caso a janela seja fechada."""
        self._fechando = True
        self.cancelar_event.set()
        self.gerenciador_logs.definir_callback(None)
        try:
            logging.getLogger("RoboESocial").removeHandler(self._log_dev_handler)
        except Exception:
            pass
        self._cancelar_render_relatorio()
        for attr in ("_busca_after_id", "_paginacao_after_id"):
            after_id = getattr(self, attr, None)
            if after_id is not None:
                try:
                    self.after_cancel(after_id)
                except Exception:
                    pass
                setattr(self, attr, None)
        if self.em_execucao:
            try:
                matar_processos_chrome_automacao()
            except Exception:
                pass
        try:
            self.destroy()
        except Exception:
            pass

    def _criar_link_modo_log(self, parent: ctk.CTkFrame) -> ctk.CTkLabel:
        lbl = ctk.CTkLabel(
            parent,
            text="Log User",
            text_color="#4ea8de",
            font=ctk.CTkFont(size=11, underline=True),
            cursor="hand2",
        )
        lbl.bind("<Button-1>", lambda _evt: self._alternar_modo_log())
        return lbl

    def _alternar_modo_log(self) -> None:
        self._modo_log = "dev" if self._modo_log == "user" else "user"
        if self._modo_log == "dev":
            texto, cor = "Log Dev", "#f39c12"
        else:
            texto, cor = "Log User", "#4ea8de"

        for lbl in (self.lbl_modo_log_sol, self.lbl_modo_log_dl):
            lbl.configure(text=texto, text_color=cor)
        self._recarregar_caixas_log()

    def _recarregar_caixas_log(self) -> None:
        conteudo = self.gerenciador_logs.renderizar_texto(self._modo_log)
        for caixa in (self.txt_log, self.txt_log_dl):
            caixa.configure(state="normal")
            caixa.delete("1.0", "end")
            if conteudo:
                caixa.insert("end", conteudo)
                caixa.see("end")
            caixa.configure(state="disabled")

    def _ao_receber_registro_log(self, registro: RegistroLog) -> None:
        def _append() -> None:
            if not registro.visivel_em(self._modo_log):
                return
            linha = registro.formatar(self._modo_log) + "\n"
            for caixa in (self.txt_log, self.txt_log_dl):
                caixa.configure(state="normal")
                caixa.insert("end", linha)
                caixa.see("end")
                caixa.configure(state="disabled")

        self._agendar_ui(_append)

    def _logar(self, msg: str, etapa: str = "", nivel: str = "") -> None:
        self.gerenciador_logs.registrar_usuario(msg, etapa=etapa, nivel=nivel)

    def _definir_estado_execucao(self, rodando: bool) -> None:
        self.em_execucao = rodando
        self.btn_executar_sol.configure(state="disabled" if rodando else "normal")
        self.btn_cancelar_sol.configure(state="normal" if rodando else "disabled")
        self.btn_executar_dl.configure(state="disabled" if rodando else "normal")
        self.btn_cancelar_dl.configure(state="normal" if rodando else "disabled")
        if not rodando:
            self._cfg_selecionados_temp = {c for c, v in self._cfg_vars_check.items() if v.get()}
            self._cfg_rascunho_linhas = {
                c: {k: ent.get().strip() for k, ent in campos.items()}
                for c, campos in self._cfg_campos_linha.items()
            }
            self._recarregar_lista_empresas()
        self._recarregar_cards_downloads()

    def _exibir_feedback(self, aba: str, mensagem: str, tipo: str = "neutro") -> None:
        alvo = self.lbl_feedback_sol if aba == "sol" else self.lbl_feedback_dl
        if not mensagem:
            alvo.configure(text="")
            alvo.pack_forget()
            return
        if tipo == "sucesso":
            cor = "#2ecc71"
        elif tipo == "erro":
            cor = "#e74c3c"
        else:
            cor = ("gray20", "gray85")
        alvo.configure(text=mensagem, text_color=cor)
        if not alvo.winfo_ismapped():
            alvo.pack(fill="x", pady=(3, 0))

    def _solicitar_cancelamento(self) -> None:
        self.cancelar_event.set()
        self._logar("Cancelamento solicitado... aguardando etapa atual finalizar.")

    def _iniciar_solicitacoes(self) -> None:
        if self.em_execucao:
            return

        certificado = self.ent_certificado.get().strip()
        if not certificado:
            self._exibir_feedback("sol", "Certificado obrigatório: informe o certificado digital.", "erro")
            return

        selecionados = self._coletar_selecionados_validados()
        if not selecionados:
            return

        itens_config: list[dict[str, Any]] = []
        for cfg in selecionados.values():
            for sub_per in _dividir_periodo_por_mes(cfg["periodo"]):
                itens_config.append({
                    "cnpj": cfg["cnpj"],
                    "razao_social": cfg.get("razao_social", ""),
                    "data_inicio": sub_per["data_inicio"],
                    "hora_inicio": sub_per.get("hora_inicio"),
                    "data_fim": sub_per["data_fim"],
                    "hora_fim": sub_per.get("hora_fim"),
                })

        try:
            validar_limite_diario_por_cnpj(itens_config, self.repo)
        except ValueError as exc:
            self._logar(str(exc))
            self._exibir_feedback("sol", str(exc), "erro")
            return

        self.cancelar_event.clear()
        self._exibir_feedback("sol", "", "neutro")
        self._definir_estado_execucao(True)
        self.prog_sol.set(0)
        self.seg_sol_visao.set("Logs")
        self._alternar_visao_solicitacao("Logs")

        def _worker() -> None:
            try:
                lote_id = executar_lote_solicitacoes(
                    certificado=certificado,
                    itens_config=itens_config,
                    repo=self.repo,
                    cancelar_event=self.cancelar_event,
                    status_cb=lambda m: (
                        self._logar(m),
                        self._agendar_ui(lambda txt=m: self.lbl_status_sol.configure(text=txt)),
                    ),
                    progresso_cb=lambda atual, total, txt: self._agendar_ui(
                        lambda: (
                            self.prog_sol.set(atual / max(total, 1)),
                            self.lbl_status_sol.configure(text=txt),
                        ),
                    ),
                    data_limite_cb=lambda dl: self._agendar_ui(
                        lambda s=dl: self._definir_data_limite_portal(s),
                    ),
                )
                msg_fim = f"Lote #{lote_id} finalizado."
                self._logar(msg_fim)
                itens_pos = self.repo.obter_itens_lote(lote_id)
                qtd_data_inv = sum(1 for it in itens_pos if it.get("status") == "Data inválida")
                if self.cancelar_event.is_set():
                    self._agendar_ui(
                        lambda lid=lote_id: self._exibir_feedback(
                            "sol", f"Lote #{lid} interrompido por cancelamento.", "erro"
                        ),
                    )
                elif qtd_data_inv:
                    dl_hoje = self._obter_data_limite_hoje()
                    dl_txt = dl_hoje.strftime("%d/%m/%Y") if dl_hoje else "portal"
                    self._agendar_ui(
                        lambda lid=lote_id, q=qtd_data_inv, d=dl_txt: self._exibir_feedback(
                            "sol",
                            f"Lote #{lid}: {q} item(ns) bloqueado(s) como 'Data inválida' (limite: {d}).",
                            "erro",
                        ),
                    )
                else:
                    self._agendar_ui(
                        lambda lid=lote_id: self._exibir_feedback(
                            "sol", f"Lote #{lid} concluído com sucesso.", "sucesso"
                        ),
                    )
            except GovBrIndisponivelError as exc:
                logging.getLogger("RoboESocial").warning("eSocial indisponível nas solicitações: %s", exc)
                msg_indisp = traduzir_erro_usuario(exc)
                self._logar(msg_indisp, etapa="PORTAL", nivel="ERRO")
                self._agendar_ui(
                    lambda m=msg_indisp: (
                        self.lbl_status_sol.configure(text="eSocial indisponível."),
                        self._exibir_feedback("sol", m, "erro"),
                    ),
                )
            except Exception as exc:
                logging.getLogger("RoboESocial").exception("Erro inesperado no lote de solicitações: %s", exc)
                msg_erro = traduzir_erro_usuario(exc, "a execução das solicitações")
                self._logar(msg_erro, etapa="SOLICITAÇÃO", nivel="ERRO")
                self._agendar_ui(
                    lambda err=msg_erro: (
                        self.lbl_status_sol.configure(text="Falha na execução."),
                        self._exibir_feedback("sol", err, "erro"),
                    ),
                )
            finally:
                self._agendar_ui(lambda: self._definir_estado_execucao(False))

        threading.Thread(target=_worker, daemon=True).start()

    def _iniciar_consulta_lotes(self, lote_ids: list[int]) -> None:
        if self.em_execucao:
            return

        pasta_destino = self.ent_pasta.get().strip()
        if not pasta_destino:
            self._exibir_feedback(
                "dl", "Pasta inválida: informe a pasta de destino dos downloads.", "erro"
            )
            return

        desc_lotes = ", ".join(f"#{lid}" for lid in lote_ids)
        apenas_pendentes = self.var_apenas_pendentes.get()
        self.cancelar_event.clear()
        self._exibir_feedback("dl", "", "neutro")
        self._definir_estado_execucao(True)
        self.prog_dl.set(0)
        self.seg_dl_visao.set("Logs")
        self._alternar_visao_downloads("Logs")

        def _worker() -> None:
            try:
                resumo = executar_consulta_lotes_downloads(
                    lote_ids=lote_ids,
                    pasta_destino=pasta_destino,
                    repo=self.repo,
                    cancelar_event=self.cancelar_event,
                    apenas_pendentes=apenas_pendentes,
                    status_cb=lambda m: (
                        self._logar(m),
                        self._agendar_ui(lambda txt=m: self.lbl_status_dl.configure(text=txt)),
                    ),
                    progresso_cb=lambda atual, total, txt: self._agendar_ui(
                        lambda: (
                            self.prog_dl.set(atual / max(total, 1)),
                            self.lbl_status_dl.configure(text=txt),
                        ),
                    ),
                )
                msg_fim = (
                    f"Consulta do(s) Lote(s) {desc_lotes} concluída: "
                    f"{resumo['baixados']} arquivo(s) baixado(s), {resumo['atualizados']} item(ns) atualizado(s)."
                )
                self._logar(msg_fim)
                if self.cancelar_event.is_set():
                    self._agendar_ui(
                        lambda dl=desc_lotes: self._exibir_feedback(
                            "dl", f"Consulta do(s) Lote(s) {dl} interrompida por cancelamento.", "erro"
                        ),
                    )
                else:
                    self._agendar_ui(lambda msg=msg_fim: self._exibir_feedback("dl", msg, "sucesso"))
            except GovBrIndisponivelError as exc:
                logging.getLogger("RoboESocial").warning(
                    "eSocial indisponível na consulta do(s) Lote(s) %s: %s", desc_lotes, exc
                )
                msg_indisp = traduzir_erro_usuario(exc)
                self._logar(msg_indisp, etapa="PORTAL", nivel="ERRO")
                self._agendar_ui(
                    lambda m=msg_indisp: (
                        self.lbl_status_dl.configure(text="eSocial indisponível."),
                        self._exibir_feedback("dl", m, "erro"),
                    ),
                )
            except Exception as exc:
                logging.getLogger("RoboESocial").exception(
                    "Erro inesperado na consulta do(s) Lote(s) %s: %s", desc_lotes, exc
                )
                msg_erro = traduzir_erro_usuario(exc, f"a consulta do(s) Lote(s) {desc_lotes}")
                self._logar(msg_erro, etapa="CONSULTA", nivel="ERRO")
                self._agendar_ui(
                    lambda err=msg_erro: (
                        self.lbl_status_dl.configure(text="Falha na consulta."),
                        self._exibir_feedback("dl", err, "erro"),
                    ),
                )
            finally:
                self._agendar_ui(lambda: self._definir_estado_execucao(False))

        threading.Thread(target=_worker, daemon=True).start()


def iniciar_interface() -> None:
    """Configura o logger global e inicia o loop principal da interface customtkinter."""
    logger = logging.getLogger("RoboESocial")
    logger.setLevel(logging.DEBUG)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setLevel(logging.INFO)
        handler.setFormatter(logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
        logger.addHandler(handler)

    app = AppESocial()
    app.mainloop()
