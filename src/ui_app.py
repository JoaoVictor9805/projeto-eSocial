import calendar
import logging
import re
import sys
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from tkinter import TclError, filedialog
from typing import Any, Callable

import customtkinter as ctk

from src.importacao_planilha import importar_empresas_planilha
from src.login_govbr import CERTIFICADO_PADRAO, matar_processos_chrome_automacao
from src.orquestrador import (
    executar_consulta_lote_downloads,
    executar_lote_solicitacoes,
    validar_limite_diario_por_cnpj,
)
from src.perfil_esocial import GovBrIndisponivelError, normalizar_cnpj
from src.repositorio_sqlite import DIAS_EXPIRACAO_LOTE, RepositorioESocial
from src.solicitacao_eventos import _separar_hora_minuto, _validar_data_br

ROOT_DIR = Path(__file__).resolve().parent.parent
PASTA_DOWNLOADS_PADRAO = ROOT_DIR / "downloads"
EMPRESAS_POR_PAGINA = 20

ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")
ctk.ThemeManager.theme["CTkEntry"]["corner_radius"] = 0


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
    if "indispon" in s or "nenhum evento" in s or "sem registros" in s:
        return "#6c757d"
    if "disponível" in s:
        return "#1f6aa5"
    if "erro" in s or "não localizado" in s or "cancelado" in s or "data inválida" in s:
        return "#c0392b"
    return "#b7791f"


_SLOTS_DATA = (0, 1, 3, 4, 6, 7, 8, 9)


def _normalizar_buffer_data(texto_atual: str) -> list[str]:
    """Constrói o template fixo DD/MM/AAAA (10 chars) mantendo sempre as barras '/'."""
    texto = str(texto_atual or "")
    if len(texto) == 10 and texto[2] == "/" and texto[5] == "/":
        buf = list(texto)
        for s in _SLOTS_DATA:
            if not buf[s].isdigit():
                buf[s] = "_"
        return buf

    m_iso = re.fullmatch(r"\s*(\d{4})-(\d{2})-(\d{2})\s*", texto)
    if m_iso:
        digitos = f"{m_iso.group(3)}{m_iso.group(2)}{m_iso.group(1)}"
    else:
        digitos = "".join(ch for ch in texto if ch.isdigit())[:8]

    buf = list("__/__/____")
    for idx_d, ch in enumerate(digitos):
        buf[_SLOTS_DATA[idx_d]] = ch
    return buf


def _proximo_slot_data(pos: int) -> int:
    for s in _SLOTS_DATA:
        if s >= pos:
            return s
    return 10


def _anterior_slot_data(pos: int) -> int | None:
    for s in reversed(_SLOTS_DATA):
        if s < pos:
            return s
    return None


def _aplicar_edicao_mascara_data(
    texto_atual: str,
    acao: str,
    idx: int,
    sel_ini: int | None = None,
    sel_fim: int | None = None,
    char: str = "",
) -> tuple[str, int]:
    """
    Aplica edição em campo de data DD/MM/AAAA preservando as barras '/' nos índices 2 e 5.
    Retorna `(novo_texto, nova_posicao_cursor)`.
    """
    buf = _normalizar_buffer_data(texto_atual)
    tem_sel = sel_ini is not None and sel_fim is not None and sel_ini != sel_fim

    if acao == "insert":
        texto_in = str(char or "")
        m_iso = re.fullmatch(r"\s*(\d{4})-(\d{2})-(\d{2})\s*", texto_in)
        if m_iso:
            texto_in = f"{m_iso.group(3)}{m_iso.group(2)}{m_iso.group(1)}"
        digitos_in = [ch for ch in texto_in if ch.isdigit()]
        if not digitos_in:
            return "".join(buf), idx
        if tem_sel:
            assert sel_ini is not None and sel_fim is not None
            for s in _SLOTS_DATA:
                if sel_ini <= s < sel_fim:
                    buf[s] = "_"
            pos = _proximo_slot_data(sel_ini)
        elif len(digitos_in) == 1 and idx >= 10 and "_" in buf:
            pos = buf.index("_")
        else:
            pos = _proximo_slot_data(idx)

        for d in digitos_in:
            slot = _proximo_slot_data(pos)
            if slot >= 10:
                break
            buf[slot] = d
            pos = slot + 1
        return "".join(buf), _proximo_slot_data(pos)

    if acao == "backspace":
        if tem_sel:
            assert sel_ini is not None and sel_fim is not None
            for s in _SLOTS_DATA:
                if sel_ini <= s < sel_fim:
                    buf[s] = "_"
            return "".join(buf), _proximo_slot_data(sel_ini)
        slot_ant = _anterior_slot_data(idx)
        if slot_ant is not None:
            buf[slot_ant] = "_"
            return "".join(buf), slot_ant
        return "".join(buf), 0

    if acao == "delete":
        if tem_sel:
            assert sel_ini is not None and sel_fim is not None
            for s in _SLOTS_DATA:
                if sel_ini <= s < sel_fim:
                    buf[s] = "_"
            return "".join(buf), _proximo_slot_data(sel_ini)
        slot_prox = _proximo_slot_data(idx)
        if slot_prox < 10:
            buf[slot_prox] = "_"
            return "".join(buf), slot_prox
        return "".join(buf), 10

    return "".join(buf), idx


def _instalar_mascara_data(
    entry: ctk.CTkEntry,
    on_change: Callable[[], None] | None = None,
) -> None:
    """Instala máscara DD/MM/AAAA no CTkEntry impedindo a remoção das barras '/'."""
    tk_ent = getattr(entry, "_entry", entry)

    def _ler_selecao() -> tuple[int | None, int | None]:
        try:
            if tk_ent.selection_present():
                return int(tk_ent.index("sel.first")), int(tk_ent.index("sel.last"))
        except Exception:
            pass
        return None, None

    def _aplicar(acao: str, char: str = "") -> str:
        atual = tk_ent.get()
        idx = int(tk_ent.index("insert"))
        sel_ini, sel_fim = _ler_selecao()
        novo, novo_idx = _aplicar_edicao_mascara_data(atual, acao, idx, sel_ini, sel_fim, char)
        tk_ent.delete(0, "end")
        tk_ent.insert(0, novo)
        tk_ent.icursor(novo_idx)
        if on_change:
            on_change()
        return "break"

    def _on_key(event: Any) -> str | None:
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
        try:
            clip = tk_ent.clipboard_get()
        except Exception:
            return "break"
        return _aplicar("insert", clip)

    def _on_cut(_event: Any = None) -> str:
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
        atual = tk_ent.get()
        norm = "".join(_normalizar_buffer_data(atual))
        if norm != atual:
            tk_ent.delete(0, "end")
            tk_ent.insert(0, norm)
        if on_change:
            on_change()

    tk_ent.bind("<KeyPress>", _on_key)
    tk_ent.bind("<<Paste>>", _on_paste)
    tk_ent.bind("<<Cut>>", _on_cut)
    tk_ent.bind("<FocusOut>", _on_focus_out)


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
        self._lote_selecionado_id: int | None = None
        self._dl_cards_lotes: dict[int, tuple[ctk.CTkFrame, ctk.CTkButton]] = {}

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
        self.txt_log = ctk.CTkTextbox(frame_sol_inf, state="disabled")

        self._construir_sol_config_conteudo(self.frame_sol_config)
        self._alternar_visao_solicitacao("Configuração do Lote")

    def _alternar_visao_solicitacao(self, escolha: str) -> None:
        self.frame_sol_config.pack_forget()
        self.txt_log.pack_forget()
        if escolha == "Logs":
            self.txt_log.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        else:
            self.frame_sol_config.pack(fill="both", expand=True, padx=12, pady=(0, 10))

    def _construir_sol_config_conteudo(self, v: ctk.CTkFrame) -> None:
        frame_periodo = ctk.CTkFrame(v)
        frame_periodo.pack(fill="x", padx=10, pady=(8, 16))

        topo_periodo = ctk.CTkFrame(frame_periodo, fg_color="transparent")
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

        linha_dt = ctk.CTkFrame(frame_periodo, fg_color="transparent")
        linha_dt.pack(fill="x", padx=12, pady=(0, 8))

        ctk.CTkLabel(linha_dt, text="Início:").pack(side="left")
        self.ent_cfg_dt_ini = ctk.CTkEntry(linha_dt, width=105)
        self.ent_cfg_dt_ini.insert(0, self.periodo_padrao.get("data_inicio") or "")
        _instalar_mascara_data(self.ent_cfg_dt_ini)
        self.ent_cfg_dt_ini.pack(side="left", padx=(4, 12))

        ctk.CTkLabel(linha_dt, text="Fim:").pack(side="left")
        self.ent_cfg_dt_fim = ctk.CTkEntry(linha_dt, width=105)
        self.ent_cfg_dt_fim.insert(0, self.periodo_padrao.get("data_fim") or "")
        _instalar_mascara_data(self.ent_cfg_dt_fim)
        self.ent_cfg_dt_fim.pack(side="left", padx=(4, 16))

        ctk.CTkLabel(linha_dt, text="Hora (se mesmo dia):").pack(side="left")
        self.ent_cfg_h_ini = ctk.CTkEntry(linha_dt, width=65)
        self.ent_cfg_h_ini.insert(0, self.periodo_padrao.get("hora_inicio") or "00:00")
        self.ent_cfg_h_ini.pack(side="left", padx=(4, 4))

        ctk.CTkLabel(linha_dt, text="às").pack(side="left")
        self.ent_cfg_h_fim = ctk.CTkEntry(linha_dt, width=65)
        self.ent_cfg_h_fim.insert(0, self.periodo_padrao.get("hora_fim") or "23:50")
        self.ent_cfg_h_fim.pack(side="left", padx=(4, 14))

        ctk.CTkButton(
            linha_dt,
            text="Aplicar Padrão na Lista",
            width=165,
            fg_color="#5a6268",
            hover_color="#495057",
            command=self._aplicar_padrao_nas_linhas,
        ).pack(side="right")

        frame_add = ctk.CTkFrame(v, fg_color="transparent")
        frame_add.pack(fill="x", padx=10, pady=(4, 2))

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

        card_empresas = ctk.CTkFrame(v, corner_radius=6)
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
        self._recarregar_lista_empresas()

    def _pagina_anterior(self) -> None:
        if self._pagina_atual > 1:
            self._preservar_rascunho_empresas()
            self._pagina_atual -= 1
            self._recarregar_lista_empresas()

    def _proxima_pagina(self) -> None:
        total_itens = len(self._empresas_filtradas_atual)
        total_paginas = max(1, (total_itens + EMPRESAS_POR_PAGINA - 1) // EMPRESAS_POR_PAGINA)
        if self._pagina_atual < total_paginas:
            self._preservar_rascunho_empresas()
            self._pagina_atual += 1
            self._recarregar_lista_empresas()

    def _atualizar_lista_empresas_manual(self) -> None:
        self._preservar_rascunho_empresas()
        self._recarregar_lista_empresas()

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

    def _recarregar_lista_empresas(self) -> None:
        for widget in self.scroll_empresas.winfo_children():
            widget.destroy()
        self._cfg_campos_linha.clear()
        self._cfg_vars_check.clear()
        self._obter_data_limite_hoje()

        todas_empresas = self.repo.listar_empresas()
        termo_busca = self.ent_busca_empresa.get() if hasattr(self, "ent_busca_empresa") else ""
        empresas = self._filtrar_empresas(todas_empresas, termo_busca)
        self._empresas_filtradas_atual = empresas

        total_itens = len(empresas)
        total_paginas = max(1, (total_itens + EMPRESAS_POR_PAGINA - 1) // EMPRESAS_POR_PAGINA)
        self._pagina_atual = max(1, min(self._pagina_atual, total_paginas))

        self.lbl_paginacao.configure(
            text=f"Página {self._pagina_atual}/{total_paginas} ({total_itens} empresa(s))"
        )
        self.btn_pag_ant.configure(state="normal" if self._pagina_atual > 1 else "disabled")
        self.btn_pag_prox.configure(state="normal" if self._pagina_atual < total_paginas else "disabled")

        if not todas_empresas:
            ctk.CTkLabel(
                self.scroll_empresas,
                text="Nenhum CNPJ cadastrado ainda. Adicione um CNPJ acima para começar.",
                text_color="#888888",
            ).pack(pady=24)
            return

        if not empresas:
            ctk.CTkLabel(
                self.scroll_empresas,
                text="Nenhuma empresa encontrada para a pesquisa informada.",
                text_color="#888888",
            ).pack(pady=24)
            return

        inicio = (self._pagina_atual - 1) * EMPRESAS_POR_PAGINA
        pagina_empresas = empresas[inicio : inicio + EMPRESAS_POR_PAGINA]

        padrao_dt_ini = self.ent_cfg_dt_ini.get().strip() or self.periodo_padrao["data_inicio"]
        padrao_dt_fim = self.ent_cfg_dt_fim.get().strip() or self.periodo_padrao["data_fim"]
        padrao_h_ini = self.ent_cfg_h_ini.get().strip() or (self.periodo_padrao.get("hora_inicio") or "00:00")
        padrao_h_fim = self.ent_cfg_h_fim.get().strip() or (self.periodo_padrao.get("hora_fim") or "23:50")

        for emp in pagina_empresas:
            cnpj_dig = emp["cnpj_digitos"]
            marcado = cnpj_dig in self._cfg_selecionados_temp
            var = ctk.BooleanVar(value=marcado)
            self._cfg_vars_check[cnpj_dig] = var

            linha = ctk.CTkFrame(self.scroll_empresas)
            linha.pack(fill="x", padx=4, pady=3)

            nome_exib = (
                f"{emp['cnpj_formatado']} - {emp['razao_social']}"
                if emp["razao_social"]
                else emp["cnpj_formatado"]
            )
            ctk.CTkCheckBox(
                linha,
                text=nome_exib,
                variable=var,
                checkbox_width=16,
                checkbox_height=16,
                corner_radius=0,
                border_width=2,
                fg_color="#6c757d",
                hover_color="#5a6268",
            ).pack(side="left", padx=(8, 6), pady=6, fill="x", expand=True)

            rascunho = self._cfg_rascunho_linhas.get(cnpj_dig, {})
            bloco_per = ctk.CTkFrame(linha, fg_color="transparent")
            bloco_per.pack(side="right", padx=(4, 8), pady=4)

            ctk.CTkLabel(bloco_per, text="Início:", font=ctk.CTkFont(size=11)).pack(side="left")
            ent_di = ctk.CTkEntry(bloco_per, width=96, height=26)
            ent_di.insert(0, rascunho.get("data_inicio", padrao_dt_ini))
            ent_di.pack(side="left", padx=(3, 4))

            ent_hi = ctk.CTkEntry(bloco_per, width=54, height=26)
            ent_hi.insert(0, rascunho.get("hora_inicio", padrao_h_ini))
            ent_hi.pack(side="left", padx=(0, 8))

            ctk.CTkLabel(bloco_per, text="Fim:", font=ctk.CTkFont(size=11)).pack(side="left")
            ent_df = ctk.CTkEntry(bloco_per, width=96, height=26)
            ent_df.insert(0, rascunho.get("data_fim", padrao_dt_fim))
            ent_df.pack(side="left", padx=(3, 4))

            ent_hf = ctk.CTkEntry(bloco_per, width=54, height=26)
            ent_hf.insert(0, rascunho.get("hora_fim", padrao_h_fim))
            ent_hf.pack(side="left", padx=(0, 0))

            self._cfg_campos_linha[cnpj_dig] = {
                "data_inicio": ent_di,
                "hora_inicio": ent_hi,
                "data_fim": ent_df,
                "hora_fim": ent_hf,
            }
            _instalar_mascara_data(ent_di)
            _instalar_mascara_data(ent_df)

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
        self._cfg_rascunho_linhas.clear()
        for campos in self._cfg_campos_linha.values():
            for chave, valor in (
                ("data_inicio", padrao["data_inicio"]),
                ("hora_inicio", padrao.get("hora_inicio") or "00:00"),
                ("data_fim", padrao["data_fim"]),
                ("hora_fim", padrao.get("hora_fim") or "23:50"),
            ):
                campos[chave].delete(0, "end")
                campos[chave].insert(0, valor)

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

    def _importar_planilha_xlsx(self) -> None:
        caminho = filedialog.askopenfilename(
            title="Selecionar planilha de empresas (.xlsx)",
            filetypes=[("Planilhas Excel", "*.xlsx"), ("Todos os arquivos", "*.*")],
        )
        if not caminho:
            return

        self._preservar_rascunho_empresas()

        class _LogImportHandler(logging.Handler):
            def __init__(self, cb):
                super().__init__(level=logging.WARNING)
                self._cb = cb

            def emit(self, record: logging.LogRecord) -> None:
                msg_rec = record.getMessage()
                if "[IMPORTACAO]" in msg_rec:
                    self._cb(msg_rec)

        logger_app = logging.getLogger("RoboESocial")
        handler_imp = _LogImportHandler(self._logar)
        logger_app.addHandler(handler_imp)
        try:
            total, ignoradas = importar_empresas_planilha(caminho, self.repo)
        except Exception as exc:
            self._exibir_feedback("sol", f"Erro ao ler planilha: {exc}", "erro")
            return
        finally:
            logger_app.removeHandler(handler_imp)

        if total == 0:
            msg = "Nenhuma empresa com CNPJ válido encontrada na planilha."
            if ignoradas:
                msg += f" ({ignoradas} linha(s) ignorada(s))."
            self._exibir_feedback("sol", msg, "erro")
            self._logar(msg)
            return

        self._recarregar_lista_empresas()

        msg = f"Planilha importada: {total} empresa(s) salva(s) na lista."
        if ignoradas:
            msg += f" ({ignoradas} linha(s) ignorada(s); veja detalhes nos Logs)."
        self._exibir_feedback("sol", msg, "sucesso")
        self._logar(msg)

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

        ctk.CTkButton(linha_dest, text="Escolher Pasta", width=130, command=self._escolher_pasta).pack(
            side="right"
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

        self.scroll_lotes = ctk.CTkScrollableFrame(frame_lotes_card)
        self.scroll_lotes.pack(fill="both", expand=True, padx=12, pady=(0, 10))

        self.txt_log_dl = ctk.CTkTextbox(frame_lotes_card, state="disabled")

    def _alternar_visao_downloads(self, escolha: str) -> None:
        self.scroll_lotes.pack_forget()
        self.txt_log_dl.pack_forget()
        if escolha == "Logs":
            self.txt_log_dl.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        else:
            self.scroll_lotes.pack(fill="both", expand=True, padx=12, pady=(0, 10))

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

        self.scroll_relatorio = ctk.CTkScrollableFrame(v, label_text="Status por Empresa / Solicitação")
        self.scroll_relatorio.pack(fill="both", expand=True, padx=8, pady=(2, 8))

    def _escolher_pasta(self) -> None:
        escolhida = filedialog.askdirectory(initialdir=self.ent_pasta.get().strip() or str(ROOT_DIR))
        if escolhida:
            self.ent_pasta.delete(0, "end")
            self.ent_pasta.insert(0, escolhida)

    def _recarregar_cards_downloads(self) -> None:
        for widget in self.scroll_lotes.winfo_children():
            widget.destroy()
        self._dl_cards_lotes.clear()

        self.repo.expirar_lotes_antigos(DIAS_EXPIRACAO_LOTE)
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

        if self._lote_selecionado_id not in lotes_validos:
            self._lote_selecionado_id = None

        if not lotes:
            ctk.CTkLabel(
                self.scroll_lotes,
                text="Nenhum lote registrado ainda. Execute uma solicitação na aba 'Solicitação'.",
                text_color="#888888",
            ).pack(pady=30)
            return

        for lote in lotes:
            lid = lote["id"]
            card = ctk.CTkFrame(self.scroll_lotes)
            card.pack(fill="x", padx=4, pady=5)

            esq = ctk.CTkFrame(card, fg_color="transparent")
            esq.pack(side="left", fill="both", expand=True, padx=12, pady=8)

            titulo = f"Lote #{lid}  |  {lote['criado_em']}  |  {lote['total_itens']} empresa(s)"
            ctk.CTkLabel(esq, text=titulo, font=ctk.CTkFont(size=13, weight="bold"), anchor="w").pack(
                fill="x"
            )

            resumo = (
                f"Baixados: {lote['total_baixados']}  |  Pendentes/Outros: {lote['total_pendentes']}  |  "
                f"Erros: {lote['total_erros']}\n"
                f"Última consulta: {lote['ultima_consulta_em'] or 'Nunca consultado'}"
            )
            ctk.CTkLabel(esq, text=resumo, justify="left", anchor="w").pack(fill="x", pady=(2, 0))

            dir_btns = ctk.CTkFrame(card, fg_color="transparent")
            dir_btns.pack(side="right", padx=12, pady=8)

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
            btn_sel = ctk.CTkButton(
                dir_btns,
                text=texto_btn,
                width=140,
                state="disabled" if bloqueado else "normal",
                command=lambda lote_id=lid: self._selecionar_lote(lote_id),
            )
            btn_sel.pack(pady=(0, 4))
            ctk.CTkButton(
                dir_btns,
                text="Ver Relatório",
                width=140,
                fg_color="#495057",
                command=lambda l=lote: self._abrir_relatorio_lote(l),
            ).pack()

            if not bloqueado:
                self._dl_cards_lotes[lid] = (card, btn_sel)

        self._atualizar_destaque_lotes()

    def _selecionar_lote(self, lote_id: int) -> None:
        self._lote_selecionado_id = None if self._lote_selecionado_id == lote_id else lote_id
        self._atualizar_destaque_lotes()

    def _atualizar_destaque_lotes(self) -> None:
        cor_padrao = ctk.ThemeManager.theme["CTkButton"]["fg_color"]
        hover_padrao = ctk.ThemeManager.theme["CTkButton"]["hover_color"]
        for lid, (card, btn_sel) in self._dl_cards_lotes.items():
            selecionado = lid == self._lote_selecionado_id
            if selecionado:
                card.configure(border_width=2, border_color="#3b8ed0", fg_color=("gray82", "#1a2636"))
                btn_sel.configure(
                    text="Selecionado ✓",
                    fg_color="#144870",
                    hover_color="#0f3757",
                )
            else:
                card.configure(
                    border_width=0,
                    fg_color=ctk.ThemeManager.theme["CTkFrame"]["fg_color"],
                )
                btn_sel.configure(
                    text="Selecionar",
                    fg_color=cor_padrao,
                    hover_color=hover_padrao,
                )

    def _executar_consulta_selecionada(self) -> None:
        if self._lote_selecionado_id is None:
            self._exibir_feedback(
                "dl", "Selecione um lote na lista antes de executar a consulta.", "erro"
            )
            return
        self._iniciar_consulta_lote(self._lote_selecionado_id)

    def _abrir_relatorio_lote(self, lote: dict[str, Any]) -> None:
        self.lbl_rel_titulo.configure(text=f"Relatório do Lote #{lote['id']}")
        self.lbl_rel_sub.configure(
            text=(
                f"Criado em: {lote['criado_em']}   |   "
                f"Última consulta: {lote['ultima_consulta_em'] or 'Nunca consultado'}\n"
                f"Certificado: {lote['certificado']}"
            )
        )

        for widget in self.scroll_relatorio.winfo_children():
            widget.destroy()

        itens = self.repo.obter_itens_lote(lote["id"])
        grupos = _agrupar_itens_relatorio_por_empresa(itens)
        for grupo in grupos:
            card = ctk.CTkFrame(self.scroll_relatorio)
            card.pack(fill="x", padx=4, pady=5)

            cab_emp = ctk.CTkFrame(card, fg_color="transparent")
            cab_emp.pack(fill="x", padx=10, pady=(8, 4))

            titulo_emp = (
                f"{grupo['razao_social']} ({grupo['cnpj_formatado']})"
                if grupo["razao_social"]
                else grupo["cnpj_formatado"]
            )
            ctk.CTkLabel(cab_emp, text=titulo_emp, font=ctk.CTkFont(size=13, weight="bold")).pack(
                side="left"
            )
            ctk.CTkLabel(
                cab_emp,
                text=f"{len(grupo['itens'])} período(s)",
                font=ctk.CTkFont(size=11),
                text_color=("gray35", "gray75"),
            ).pack(side="right")

            for it in grupo["itens"]:
                bloco_per = ctk.CTkFrame(card, fg_color=("gray86", "gray17"), corner_radius=6)
                bloco_per.pack(fill="x", padx=10, pady=(0, 6))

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
                ctk.CTkLabel(
                    topo,
                    text=it["status"],
                    text_color="white",
                    fg_color=_cor_status(it["status"]),
                    corner_radius=6,
                    padx=8,
                    pady=2,
                ).pack(side="right")

                extras: list[str] = []
                if it.get("detalhe_status"):
                    extras.append(f"Detalhe: {it['detalhe_status']}")
                if it.get("arquivo_baixado"):
                    extras.append(f"Arquivo: {it['arquivo_baixado']}")
                if extras:
                    ctk.CTkLabel(bloco_per, text="\n".join(extras), justify="left", anchor="w").pack(
                        fill="x", padx=8, pady=(0, 6)
                    )

        self._mostrar_subtela_downloads(self.view_dl_relatorio)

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
        if self._busca_after_id is not None:
            try:
                self.after_cancel(self._busca_after_id)
            except Exception:
                pass
            self._busca_after_id = None
        if self.em_execucao:
            try:
                matar_processos_chrome_automacao()
            except Exception:
                pass
        try:
            self.destroy()
        except Exception:
            pass

    def _logar(self, msg: str) -> None:
        def _append() -> None:
            hora = datetime.now().strftime("%H:%M:%S")
            linha = f"[{hora}] {msg}\n"
            for caixa in (self.txt_log, self.txt_log_dl):
                caixa.configure(state="normal")
                caixa.insert("end", linha)
                caixa.see("end")
                caixa.configure(state="disabled")

        self._agendar_ui(_append)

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
                msg_indisp = f"eSocial indisponível: {exc}"
                self._logar(msg_indisp)
                self._agendar_ui(
                    lambda m=msg_indisp: (
                        self.lbl_status_sol.configure(text="eSocial indisponível."),
                        self._exibir_feedback("sol", m, "erro"),
                    ),
                )
            except Exception as exc:
                self._logar(f"ERRO: {exc}")
                self._agendar_ui(
                    lambda err=str(exc): (
                        self.lbl_status_sol.configure(text="Falha na execução."),
                        self._exibir_feedback("sol", f"Erro na execução: {err}", "erro"),
                    ),
                )
            finally:
                self._agendar_ui(lambda: self._definir_estado_execucao(False))

        threading.Thread(target=_worker, daemon=True).start()

    def _iniciar_consulta_lote(self, lote_id: int) -> None:
        if self.em_execucao:
            return

        pasta_destino = self.ent_pasta.get().strip()
        if not pasta_destino:
            self._exibir_feedback(
                "dl", "Pasta inválida: informe a pasta de destino dos downloads.", "erro"
            )
            return

        apenas_pendentes = self.var_apenas_pendentes.get()
        self.cancelar_event.clear()
        self._exibir_feedback("dl", "", "neutro")
        self._definir_estado_execucao(True)
        self.prog_dl.set(0)
        self.seg_dl_visao.set("Logs")
        self._alternar_visao_downloads("Logs")

        def _worker() -> None:
            try:
                resumo = executar_consulta_lote_downloads(
                    lote_id=lote_id,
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
                    f"Consulta do Lote #{lote_id} concluída: "
                    f"{resumo['baixados']} arquivo(s) baixado(s), {resumo['atualizados']} item(ns) atualizado(s)."
                )
                self._logar(msg_fim)
                if self.cancelar_event.is_set():
                    self._agendar_ui(
                        lambda lid=lote_id: self._exibir_feedback(
                            "dl", f"Consulta do Lote #{lid} interrompida por cancelamento.", "erro"
                        ),
                    )
                else:
                    self._agendar_ui(lambda msg=msg_fim: self._exibir_feedback("dl", msg, "sucesso"))
            except GovBrIndisponivelError as exc:
                msg_indisp = f"eSocial indisponível: {exc}"
                self._logar(msg_indisp)
                self._agendar_ui(
                    lambda m=msg_indisp: (
                        self.lbl_status_dl.configure(text="eSocial indisponível."),
                        self._exibir_feedback("dl", m, "erro"),
                    ),
                )
            except Exception as exc:
                self._logar(f"ERRO na consulta do Lote #{lote_id}: {exc}")
                self._agendar_ui(
                    lambda err=str(exc): (
                        self.lbl_status_dl.configure(text="Falha na consulta."),
                        self._exibir_feedback("dl", f"Erro na consulta: {err}", "erro"),
                    ),
                )
            finally:
                self._agendar_ui(lambda: self._definir_estado_execucao(False))

        threading.Thread(target=_worker, daemon=True).start()


def iniciar_interface() -> None:
    """Configura o logger global e inicia o loop principal da interface customtkinter."""
    logger = logging.getLogger("RoboESocial")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
        logger.addHandler(handler)

    app = AppESocial()
    app.mainloop()
