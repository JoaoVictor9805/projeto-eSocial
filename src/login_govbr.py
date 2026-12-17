import os
import sys
import warnings

# Define STA (Single-Threaded Apartment) antes de qualquer importação do pywinauto/comtypes
if not hasattr(sys, "coinit_flags"):
    sys.coinit_flags = 2
warnings.filterwarnings("ignore", message=".*Apply externally defined coinit_flags.*")

import ctypes
from contextlib import contextmanager
import json
import logging
import re
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional


def _ativar_dpi_per_monitor_processo() -> None:
    """
    Configura o processo como Per-Monitor DPI Aware v2 antes de importar o pyautogui
    (que chama SetProcessDPIAware e travaria o processo em System DPI Aware, causando
    divergência de coordenadas entre ImageGrab e GetSystemMetrics/SetCursorPos em múltiplos monitores).
    """
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.windll.user32
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = ctypes.c_bool
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
            return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:
        pass


_ativar_dpi_per_monitor_processo()

from PIL import Image, ImageGrab
import pyautogui

pyautogui.FAILSAFE = False
from pywinauto import Desktop
from pywinauto.keyboard import send_keys

# ==============================================================================
# CONFIGURAÇÕES E CAMINHOS (eSocial)
# ==============================================================================
# Altere aqui o link inicial caso utilize outra URL de entrada do eSocial
URL_LOGIN = "https://login.esocial.gov.br/login.aspx"

# Certificado padrão buscado no modal de seleção de certificados (Nome/Razão Social, CNPJ/CPF ou Nome:Documento)
CERTIFICADO_PADRAO = "J E A ASSESSORIA EMPRESARIAL LTDA:27946340000166"

# Configurações do Chrome Real e Porta CDP
CHROME_PATH = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
CHROME_USER_DATA_NAME = "User Data_RoboESocial"
_LOCAL_APPDATA = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
CHROME_USER_DATA = _LOCAL_APPDATA / "Google" / "Chrome" / CHROME_USER_DATA_NAME
CDP_PORT = 9222


def _localizar_executavel_chrome() -> str:
    """Localiza o executável do Google Chrome no Windows com fallbacks padrão."""
    candidatos = [
        Path(CHROME_PATH),
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
        / "Google"
        / "Chrome"
        / "Application"
        / "chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
        / "Google"
        / "Chrome"
        / "Application"
        / "chrome.exe",
        _LOCAL_APPDATA / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    for cand in candidatos:
        if cand.is_file():
            return str(cand)

    no_path = shutil.which("chrome") or shutil.which("chrome.exe")
    if no_path:
        return no_path

    raise FileNotFoundError(
        "Google Chrome não encontrado nos caminhos padrão nem no PATH do sistema."
    )

# Delays para acompanhamento visual e estabilidade
DELAY_ENTRE_ACOES_S = 0.5
DELAY_SLOW_MO_MS = 80
# DELAY_SLOW_MO_MS = 3000

# Palavras-chave no título da janela do Chrome que indicam que o navegador já
# redirecionou para dentro do portal (ex.: cookie/sessão ativa)
PALAVRAS_TITULO_PORTAL_LOGADO = ("esocial.gov.br/portal/Home",)

logger = logging.getLogger("RoboESocial")


def obter_caminho_recurso(caminho_relativo: str) -> Path:
    """
    Retorna o caminho absoluto do recurso relativo à pasta 'eSocial',
    compatível com execução direta em Python ou empacotamento PyInstaller.
    """
    if getattr(sys, "frozen", False):
        base_meipass = getattr(sys, "_MEIPASS", None)
        if base_meipass:
            c = Path(base_meipass) / caminho_relativo
            if c.exists():
                return c

        exe_dir = Path(sys.executable).resolve().parent
        c_exe = exe_dir / caminho_relativo
        if c_exe.exists():
            return c_exe

        c_internal = exe_dir / "_internal" / caminho_relativo
        if c_internal.exists():
            return c_internal

    script_dir = Path(__file__).resolve().parent
    if (script_dir / caminho_relativo).exists():
        return script_dir / caminho_relativo
    if (script_dir.parent / caminho_relativo).exists():
        return script_dir.parent / caminho_relativo

    return script_dir.parent / caminho_relativo


# Imagens de referência para o login físico via PyAutoGUI
_caminho_assets = obter_caminho_recurso("assets/capturasDeTela")

if _caminho_assets.exists():
    IMG_DIR = _caminho_assets
else:
    IMG_DIR = obter_caminho_recurso("capturasDeTela")

IMG_GOVBR = IMG_DIR / "EntrarComGov.png"
IMG_CERT = IMG_DIR / "SeuCertificadoDigital.png"
IMG_OK = IMG_DIR / "Ok.png"
IMG_CAPTCHA_AVANCAR = IMG_DIR / "CaptchaAvancar.png"
IMG_CAPTCHA_HAND = IMG_DIR / "CaptchaHand.png"
IMG_DEBUG_ERRO = IMG_DIR / "debug_tela_erro.png"


class CaptchaDetectadoException(Exception):
    """Exceção levantada quando um desafio hCaptcha é detectado durante o login gov.br."""
    pass


class VerificacaoDuasEtapasException(Exception):
    """Exceção levantada quando a tela de Verificação em duas etapas (2FA) do gov.br é detectada."""
    pass


@dataclass
class ResultadoLoginCertificado:
    sucesso: bool
    status: str
    mensagem: str
    certificado_resolvido: str = ""
    ja_estava_logado: bool = False


# ==============================================================================
# FUNÇÕES DE SISTEMA OPERACIONAL (PORTAS, CHROME E PYAUTOGUI)
# ==============================================================================
CHROME_PROC: Optional[subprocess.Popen] = None


def porta_em_uso(porta: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", porta)) == 0


def _obter_pids_chrome_automacao() -> set[int]:
    """Retorna os PIDs dos processos Chrome pertencentes exclusivamente ao perfil da automação."""
    pids: set[int] = set()
    if CHROME_PROC is not None and CHROME_PROC.poll() is None:
        pids.add(int(CHROME_PROC.pid))

    try:
        ps_cmd = (
            "& { Get-CimInstance Win32_Process | "
            f"Where-Object {{ $_.Name -eq 'chrome.exe' -and $_.CommandLine -like '*{CHROME_USER_DATA_NAME}*' }} | "
            "Select-Object -ExpandProperty ProcessId }"
        )
        res = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=6,
        )
        for linha in res.stdout.splitlines():
            linha = linha.strip()
            if linha.isdigit():
                pids.add(int(linha))
    except Exception:
        pass

    return pids


def _pid_janela(win) -> Optional[int]:
    """Extrai o process_id de uma janela UIA de forma segura."""
    try:
        pid = getattr(win.element_info, "process_id", None)
        return int(pid) if pid is not None else None
    except Exception:
        return None


def _eh_janela_chrome_automacao(win, pids_automacao: set[int]) -> bool:
    """Verifica se a janela UIA pertence ao Chrome da automação (nunca ao Chrome pessoal)."""
    try:
        cls = win.class_name()
        if cls != "Chrome_WidgetWin_1":
            return False
        win_pid = _pid_janela(win)
        if not pids_automacao or win_pid is None:
            return False
        return win_pid in pids_automacao
    except Exception:
        return False


def matar_processos_chrome_automacao():
    """
    Encerra todos os processos do Chrome vinculados à automação
    (porta CDP ou pasta User Data_RoboESocial) sem afetar o Chrome pessoal do usuário.
    """
    global CHROME_PROC

    if CHROME_PROC is not None:
        try:
            pid = CHROME_PROC.pid
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
        except Exception:
            pass
        CHROME_PROC = None

    try:
        resultado = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        pids_para_matar = set()
        for linha in resultado.stdout.splitlines():
            partes = linha.strip().split()
            if len(partes) >= 5 and f":{CDP_PORT}" in partes[1] and "LISTENING" in partes:
                pid_str = partes[-1]
                if pid_str.isdigit() and int(pid_str) > 0:
                    pids_para_matar.add(pid_str)
        for p_id in pids_para_matar:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", p_id],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
    except Exception:
        pass

    try:
        ps_cmd = (
            "& { Get-CimInstance Win32_Process | "
            f"Where-Object {{ $_.Name -eq 'chrome.exe' -and $_.CommandLine -like '*{CHROME_USER_DATA_NAME}*' }} | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force } }"
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=6,
        )
    except Exception:
        pass


def liberar_porta_se_ocupada():
    """Fecha processos órfãos na porta CDP para garantir uma inicialização limpa."""
    if porta_em_uso(CDP_PORT):
        logger.info(f"[SISTEMA] Porta {CDP_PORT} em uso. Encerrando processos anteriores do Chrome...")
        matar_processos_chrome_automacao()
        time.sleep(1)


def _limpar_sessao_perfil_chrome(user_data_dir: Path = CHROME_USER_DATA) -> None:
    """Remove abas/sessões salvas do perfil persistente para evitar restauração da tela de saída."""
    perfil_default = user_data_dir / "Default"
    if not perfil_default.exists():
        return

    pasta_sessions = perfil_default / "Sessions"
    if pasta_sessions.exists():
        shutil.rmtree(pasta_sessions, ignore_errors=True)

    for nome_arq in ("Current Session", "Last Session", "Current Tabs", "Last Tabs"):
        arq = perfil_default / nome_arq
        try:
            if arq.exists():
                arq.unlink()
        except Exception:
            pass

    prefs_path = perfil_default / "Preferences"
    if prefs_path.exists():
        try:
            prefs = json.loads(prefs_path.read_text(encoding="utf-8"))
            if isinstance(prefs, dict):
                perfil = prefs.setdefault("profile", {})
                if isinstance(perfil, dict):
                    perfil["exit_type"] = "Normal"
                    perfil["exited_cleanly"] = True
                prefs_path.write_text(json.dumps(prefs, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass


def iniciar_chrome_hibrido(url_login: str = URL_LOGIN):
    """
    Inicia o executável oficial do Google Chrome com perfil persistente e porta CDP.
    O Playwright NÃO é conectado durante a inicialização, evitando sinalização de automação no gov.br.
    """
    global CHROME_PROC
    chrome_exe = _localizar_executavel_chrome()
    CHROME_USER_DATA.mkdir(parents=True, exist_ok=True)
    _limpar_sessao_perfil_chrome(CHROME_USER_DATA)
    cmd = [
        chrome_exe,
        f"--remote-debugging-port={CDP_PORT}",
        f"--user-data-dir={CHROME_USER_DATA}",
        "--window-position=0,0",
        "--start-maximized",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-session-crashed-bubble",
        "--hide-crash-restore-bubble",
        "--disable-blink-features=AutomationControlled",
        url_login,
    ]
    CHROME_PROC = subprocess.Popen(cmd)
    for _ in range(20):
        if porta_em_uso(CDP_PORT):
            break
        time.sleep(0.5)


def focar_janela_segura(win, *args, **kwargs):
    """
    Garante foco e primeiro plano na janela alvo superando Foreground Lock / Focus-Stealing do Windows.
    """
    try:
        hwnd = win.handle if hasattr(win, "handle") else int(win)
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        if not user32.IsZoomed(hwnd):
            user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE

        h_fore = user32.GetForegroundWindow()
        target_thread = user32.GetWindowThreadProcessId(hwnd, None)
        fore_thread = user32.GetWindowThreadProcessId(h_fore, None) if h_fore else 0
        app_thread = kernel32.GetCurrentThreadId()

        attached_fore = False
        attached_app = False

        if fore_thread and target_thread and fore_thread != target_thread:
            attached_fore = bool(user32.AttachThreadInput(fore_thread, target_thread, True))
        if app_thread and target_thread and app_thread != target_thread:
            attached_app = bool(user32.AttachThreadInput(app_thread, target_thread, True))

        try:
            user32.keybd_event(0x12, 0, 0, 0)
            user32.keybd_event(0x12, 0, 2, 0)
            user32.SwitchToThisWindow(hwnd, True)
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached_fore:
                user32.AttachThreadInput(fore_thread, target_thread, False)
            if attached_app:
                user32.AttachThreadInput(app_thread, target_thread, False)

        time.sleep(0.5)
    except Exception:
        pass


def obter_janela_chrome(timeout_segundos: int = 30):
    """Localiza exclusivamente a janela principal do Google Chrome da automação (via PID/perfil)."""
    desktop = Desktop(backend="uia")
    fim = time.time() + timeout_segundos
    while time.time() < fim:
        try:
            pids_automacao = _obter_pids_chrome_automacao()
            for win in desktop.windows():
                if not _eh_janela_chrome_automacao(win, pids_automacao):
                    continue
                txt_lower = (win.window_text() or "").lower()
                if txt_lower:
                    focar_janela_segura(win)
                    return win
        except Exception:
            pass
        time.sleep(0.8)
    raise TimeoutError("Janela do Google Chrome da automação não encontrada dentro do tempo limite.")


@contextmanager
def _contexto_dpi_per_monitor():
    """
    Garante temporariamente DPI Awareness Per-Monitor v2 na thread atual para alinhar
    capturas ImageGrab(all_screens=True), GetSystemMetrics e SetCursorPos mesmo se o
    processo já tiver sido iniciado em System DPI Aware.
    """
    if sys.platform != "win32":
        yield
        return

    prev_ctx = None
    user32 = None
    try:
        user32 = ctypes.windll.user32
        user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        prev_ctx = user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        prev_ctx = None

    try:
        yield
    finally:
        if prev_ctx and user32 is not None:
            try:
                user32.SetThreadDpiAwarenessContext(prev_ctx)
            except Exception:
                pass


def clicar_robusto(pos_x: int, pos_y: int):
    """Move o mouse e dispara um clique físico completo e deliberado (mouseDown + mouseUp)."""
    with _contexto_dpi_per_monitor():
        pyautogui.moveTo(pos_x, pos_y, duration=0.6)
        time.sleep(0.25)
        pyautogui.mouseDown()
        time.sleep(0.2)
        pyautogui.mouseUp()
        time.sleep(0.2)


def _carregar_imagem_pil(caminho_imagem: Path) -> Image.Image:
    """
    Carrega uma imagem via Pillow em memória.
    Evita falha do cv2.imread no Windows quando o caminho contém acentos (ex.: 'Estágio').
    """
    with Image.open(caminho_imagem) as img:
        return img.copy()


def _obter_escalas_dpi() -> list[float]:
    """
    Retorna os fatores de escala a testar no template matching, priorizando 1.0x e
    o fator de DPI atual do Windows para suportar assets capturados em monitores diferentes.
    """
    escalas = [1.0]
    try:
        dpi = ctypes.windll.user32.GetDpiForSystem()
        if dpi > 0:
            fator_atual = round(dpi / 96.0, 2)
            for fator in (fator_atual, round(1.0 / fator_atual, 2)):
                if fator > 0 and fator not in escalas:
                    escalas.append(fator)
    except Exception:
        pass

    for fator in (1.25, 1.5, 0.8, 1.1, 0.9, 1.75, 2.0, 0.75, 0.67):
        if fator not in escalas:
            escalas.append(fator)

    return escalas


def _redimensionar_pil(imagem: Image.Image, escala: float) -> Image.Image:
    """Redimensiona uma imagem PIL pelo fator informado usando interpolação LANCZOS."""
    if abs(escala - 1.0) < 1e-3:
        return imagem
    resampling = Image.Resampling.LANCZOS if hasattr(Image, "Resampling") else Image.LANCZOS
    largura = max(1, round(imagem.width * escala))
    altura = max(1, round(imagem.height * escala))
    return imagem.resize((largura, altura), resampling)


def localizar_imagem(
    caminho_imagem: Path,
    confidence: float = 0.8,
    grayscale: bool = True,
    tentar_fallback_conf: bool = True,
    tela: Optional[Image.Image] = None,
):
    """
    Localiza o centro da imagem na tela com tolerância a ClearType (grayscale)
    e compensação automática de escala/DPI entre monitores (multi-escala).
    """
    if not caminho_imagem.exists():
        logger.warning(f"[IMAGEM] Asset não encontrado em: {caminho_imagem}")
        return None

    try:
        imagem_pil = _carregar_imagem_pil(caminho_imagem)
    except Exception as e:
        logger.warning(f"[IMAGEM] Erro ao abrir asset '{caminho_imagem.name}': {e}")
        return None

    offset_x = 0
    offset_y = 0
    try:
        if tela is not None:
            haystack = tela
        else:
            with _contexto_dpi_per_monitor():
                haystack = ImageGrab.grab(all_screens=True)
                offset_x = int(ctypes.windll.user32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
                offset_y = int(ctypes.windll.user32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
    except Exception as e:
        logger.warning(f"[IMAGEM] Erro ao capturar screenshot da tela: {e}")
        return None

    niveis_conf = (confidence, max(0.65, confidence - 0.1)) if tentar_fallback_conf else (confidence,)
    escalas = _obter_escalas_dpi()

    for conf in niveis_conf:
        for escala in escalas:
            imagem_teste = _redimensionar_pil(imagem_pil, escala)
            if (
                imagem_teste.width < 4
                or imagem_teste.height < 4
                or imagem_teste.width > haystack.width
                or imagem_teste.height > haystack.height
            ):
                continue

            try:
                box = pyautogui.locate(imagem_teste, haystack, confidence=conf, grayscale=grayscale)
                if box:
                    centro = pyautogui.center(box)
                    if abs(escala - 1.0) >= 1e-3:
                        logger.info(
                            f"[IMAGEM] '{caminho_imagem.name}' localizado com ajuste de escala {escala:.2f}x "
                            f"(confidence={conf:.2f})."
                        )
                    return pyautogui.Point(int(centro.x) + offset_x, int(centro.y) + offset_y)
            except pyautogui.ImageNotFoundException:
                continue
            except NotImplementedError:
                logger.error(
                    "[IMAGEM] OpenCV (opencv-python) não está instalado; não é possível usar 'confidence'. "
                    "Tentando correspondência exata sem 'confidence'."
                )
                try:
                    box = pyautogui.locate(imagem_pil, haystack, grayscale=grayscale)
                    if box:
                        centro = pyautogui.center(box)
                        return pyautogui.Point(int(centro.x) + offset_x, int(centro.y) + offset_y)
                except pyautogui.ImageNotFoundException:
                    return None
                except Exception as e_fallback:
                    logger.warning(f"[IMAGEM] Falha na busca exata por '{caminho_imagem.name}': {e_fallback}")
                    return None
                return None
            except Exception as e:
                logger.warning(
                    f"[IMAGEM] Erro ao localizar '{caminho_imagem.name}' "
                    f"(escala={escala:.2f}, confidence={conf:.2f}): {e}"
                )

    return None


def fechar_navegador(browser=None, context=None, page=None):
    """Fecha a janela do Chrome da automação e encerra todas as conexões de forma limpa."""
    try:
        if context and page and not page.is_closed():
            cdp = context.new_cdp_session(page)
            cdp.send("Browser.close")
            time.sleep(0.5)
    except Exception:
        pass

    try:
        if browser:
            browser.close()
            time.sleep(0.3)
    except Exception:
        pass

    for _ in range(10):
        if not porta_em_uso(CDP_PORT):
            break
        time.sleep(0.25)

    if porta_em_uso(CDP_PORT):
        matar_processos_chrome_automacao()

    try:
        pids_automacao = _obter_pids_chrome_automacao()
        if pids_automacao:
            desktop = Desktop(backend="uia")
            for win in desktop.windows():
                if _eh_janela_chrome_automacao(win, pids_automacao):
                    win.close()
    except Exception:
        pass

    for _ in range(6):
        if not porta_em_uso(CDP_PORT):
            break
        time.sleep(0.5)

    time.sleep(0.5)


# ==============================================================================
# DETECÇÃO DE CAPTCHA E 2FA NO GOV.BR
# ==============================================================================
def detectar_presenca_captcha() -> bool:
    """
    Verifica se o desafio hCaptcha surgiu na tela durante a autenticação gov.br.
    Utiliza 3 métodos complementares:
    1. Detecção cromática na cor turquesa (#028490) do hCaptcha.
    2. Correspondência de imagem PyAutoGUI (ícone da mãozinha ou botão 'Avançar').
    3. Inspeção UIA no Windows procurando por termos explícitos do desafio hCaptcha.
    """
    teal_count = 0
    shot = None
    try:
        shot = pyautogui.screenshot()
        w, h = shot.size
        box = (int(w * 0.15), int(h * 0.05), int(w * 0.85), int(h * 0.95))
        cropped = shot.crop(box)
        pixels = cropped.get_flattened_data() if hasattr(cropped, "get_flattened_data") else cropped.getdata()
        for p in pixels:
            if p[0] < 40 and 95 < p[1] < 155 and 110 < p[2] < 170:
                teal_count += 1
                if teal_count >= 1500:
                    logger.warning(
                        f"[CAPTCHA] Desafio hCaptcha detectado por padrão cromático ({teal_count} pixels turquesa identificados)!"
                    )
                    return True
    except Exception as e_cor:
        logger.debug(f"Erro na checagem cromática de captcha: {e_cor}")

    try:
        if IMG_CAPTCHA_HAND.exists():
            pos_hand = localizar_imagem(
                IMG_CAPTCHA_HAND,
                confidence=0.85,
                grayscale=False,
                tentar_fallback_conf=False,
                tela=shot,
            )
            if pos_hand:
                logger.warning(
                    f"[CAPTCHA] Desafio hCaptcha detectado pelo ícone da mãozinha em ({pos_hand.x}, {pos_hand.y})!"
                )
                return True

        if IMG_CAPTCHA_AVANCAR.exists():
            pos_avancar = localizar_imagem(
                IMG_CAPTCHA_AVANCAR,
                confidence=0.85,
                grayscale=False,
                tentar_fallback_conf=False,
                tela=shot,
            )
            if pos_avancar:
                if teal_count >= 300:
                    logger.warning(
                        f"[CAPTCHA] Desafio hCaptcha detectado pelo botão 'Avançar' em ({pos_avancar.x}, {pos_avancar.y}) "
                        f"confirmado por {teal_count} pixels turquesa!"
                    )
                    return True
                else:
                    logger.debug(
                        f"Botão semelhante a 'Avançar' em ({pos_avancar.x}, {pos_avancar.y}) ignorado por falta de indícios cromáticos do hCaptcha."
                    )
    except Exception as e_img:
        logger.debug(f"Erro na checagem por imagem de captcha: {e_img}")

    try:
        desktop = Desktop(backend="uia")
        for win in desktop.windows():
            titulo = win.window_text().lower()
            if any(
                ignorar in titulo
                for ignorar in [
                    "antigravity",
                    "visual studio code",
                    "vscode",
                    "microsoft edge",
                    "msedge",
                    "agendador de tarefas",
                    "task scheduler",
                ]
            ):
                continue
            if any(k in titulo for k in ["gov.br", "acesse sua conta"]):
                for desc in win.descendants():
                    txt = (desc.window_text() or desc.element_info.name or "").lower()
                    if any(term in txt for term in ["clique nos itens", "clique em cada", "hcaptcha", "desafio"]):
                        logger.warning(f"[CAPTCHA] Desafio hCaptcha detectado via UIA pelo texto: '{txt}'!")
                        return True
    except Exception:
        pass

    return False


def detectar_presenca_2fa_uia() -> bool:
    """
    Verifica via UIA no Windows se a tela de Verificação em duas etapas (2FA) do gov.br está visível.
    """
    try:
        desktop = Desktop(backend="uia")
        for win in desktop.windows():
            titulo = win.window_text().lower()
            if any(
                ignorar in titulo
                for ignorar in [
                    "antigravity",
                    "visual studio code",
                    "vscode",
                    "microsoft edge",
                    "msedge",
                    "agendador de tarefas",
                    "task scheduler",
                ]
            ):
                continue
            if any(k in titulo for k in ["gov.br", "acesse sua conta", "chrome"]):
                for desc in win.children():
                    txt = (desc.window_text() or desc.element_info.name or "").lower()
                    if any(
                        term in txt
                        for term in [
                            "verificação em duas etapas",
                            "verificacao em duas etapas",
                            "duas etapas",
                            "código de acesso",
                            "codigo de acesso",
                            "gerar código de acesso",
                            "gerar codigo de acesso",
                            "confirme sua identidade",
                        ]
                    ):
                        logger.warning(f"[2FA] Tela de Verificação em duas etapas detectada via UIA: '{txt}'!")
                        return True
    except Exception:
        pass
    return False


# ==============================================================================
# FLUXO DE LOGIN GOV.BR ATÉ SELECIONAR E CONFIRMAR (OK) NO CERTIFICADO
# ==============================================================================
def clicar_botao_govbr_garantido(
    timeout_segundos: int = 25,
    imagem_botao: Path = IMG_GOVBR,
) -> bool:
    """
    Localiza e clica no botão 'Entrar com gov.br', garantindo que o clique
    realmente acionou a transição de tela.
    """
    fim = time.time() + timeout_segundos
    while time.time() < fim:
        pos = localizar_imagem(imagem_botao, confidence=0.8)
        if pos:
            logger.info(f"[FASE 1 - SO] 'Entrar com gov.br' localizado em ({pos.x}, {pos.y}). Clicando...")
            clicar_robusto(pos.x, pos.y)
            time.sleep(2)

            if not localizar_imagem(imagem_botao, confidence=0.8):
                logger.info("[FASE 1 - SO] Botão 'Entrar com gov.br' clicado com sucesso!")
                return True
            else:
                logger.info("[FASE 1 - SO] Tentando segundo clique de ativação...")
                clicar_robusto(pos.x, pos.y)
                time.sleep(2)
                return True
        time.sleep(0.8)

    return False


def _janela_chrome_ja_no_portal(palavras_titulo: tuple[str, ...] = PALAVRAS_TITULO_PORTAL_LOGADO) -> bool:
    """
    Verifica via UIA se a janela do Chrome da automação já saiu da tela de autenticação do gov.br
    e entrou no portal destino (ex.: redirecionamento automático por cookie/sessão).
    """
    try:
        pids_automacao = _obter_pids_chrome_automacao()
        desktop = Desktop(backend="uia")
        for win in desktop.windows():
            if not _eh_janela_chrome_automacao(win, pids_automacao):
                continue
            titulo = (win.window_text() or "").lower()
            if (
                titulo
                and any(p in titulo for p in palavras_titulo)
                and "gov.br" not in titulo
                and "acesse sua conta" not in titulo
                and "login" not in titulo
            ):
                return True
    except Exception:
        pass
    return False


def clicar_botao_certificado_garantido(
    timeout_segundos: int = 30,
    imagem_cert: Path = IMG_CERT,
):
    """
    Aguarda e clica em 'Seu certificado digital' na tela do sso.acesso.gov.br.
    Se detectar captcha, levanta CaptchaDetectadoException imediatamente.
    """
    logger.info(f"[FASE 1 - SO] Preparando tela para 'Seu certificado digital' (timeout={timeout_segundos}s)...")
    time.sleep(1.5)

    if _janela_chrome_ja_no_portal():
        logger.info("[FASE 1 - SO] Navegador já redirecionado para o portal; pulando seleção na tela do gov.br.")
        return "JA_LOGADO"

    fim = time.time() + timeout_segundos

    while time.time() < fim:
        if _janela_chrome_ja_no_portal():
            logger.info("[FASE 1 - SO] Navegador já redirecionado para o portal; encerrando busca no gov.br.")
            return "JA_LOGADO"

        if detectar_presenca_captcha():
            raise CaptchaDetectadoException("hCaptcha detectado na tela do gov.br antes de selecionar certificado.")

        if detectar_presenca_2fa_uia():
            raise VerificacaoDuasEtapasException("Tela de Verificação em duas etapas (2FA) detectada na tela do gov.br.")

        pos = localizar_imagem(imagem_cert, confidence=0.75)
        if pos:
            logger.info(f"[FASE 1 - SO] 'Seu certificado digital' ENCONTRADO em ({pos.x}, {pos.y})! Clicando...")
            clicar_robusto(pos.x, pos.y)
            time.sleep(2.5)
            if detectar_presenca_captcha():
                raise CaptchaDetectadoException("hCaptcha detectado logo após clicar em 'Seu certificado digital'.")
            return True

        time.sleep(0.8)

    logger.warning(f"[FASE 1 - SO] 'Seu certificado digital' não foi localizado em {timeout_segundos}s.")
    try:
        pyautogui.screenshot(str(IMG_DEBUG_ERRO))
        logger.info(f"[DIAGNÓSTICO] Screenshot da tela salvo em: {IMG_DEBUG_ERRO.name}")
    except Exception:
        pass

    return False


def confirmar_popup_certificado(timeout_segundos: int = 25) -> bool:
    """
    Aguarda o popup nativo de seleção de certificado e clica em OK.
    Tenta por visão computacional (PyAutoGUI) e conta com fallbacks via UIA e ENTER.
    """
    logger.info("[FASE 1 - SO] Aguardando popup de seleção de certificado...")
    time.sleep(1.0)
    fim = time.time() + timeout_segundos
    tentativa = 0

    while time.time() < fim:
        tentativa += 1

        if detectar_presenca_captcha():
            raise CaptchaDetectadoException("hCaptcha detectado durante confirmação do popup de certificado.")

        pos_ok = localizar_imagem(IMG_OK, confidence=0.7)
        if pos_ok:
            logger.info(f"[FASE 1 - SO] Botão 'OK' do certificado encontrado em ({pos_ok.x}, {pos_ok.y})!")
            time.sleep(0.5)
            clicar_robusto(pos_ok.x, pos_ok.y)
            time.sleep(2.0)
            return True

        try:
            desktop = Desktop(backend="uia")
            for win in desktop.windows():
                titulo = win.window_text().lower()
                if any(
                    ignorar in titulo
                    for ignorar in [
                        "antigravity",
                        "visual studio code",
                        "vscode",
                        "microsoft edge",
                        "msedge",
                        "agendador de tarefas",
                        "task scheduler",
                    ]
                ):
                    continue
                palavras_chave = [
                    "gov.br",
                    "acesse sua conta",
                    "selecionar um certificado",
                    "certificado",
                    "segurança do windows",
                    "windows security",
                    "segurança",
                ]
                if any(k in titulo for k in palavras_chave):
                    btns_ok = win.descendants(control_type="Button", title="OK")
                    if btns_ok:
                        logger.info("[FASE 1 - SO] Botão 'OK' do certificado acionado via UIA!")
                        try:
                            focar_janela_segura(win)
                        except Exception:
                            pass
                        time.sleep(0.5)
                        btns_ok[0].click_input()
                        time.sleep(2.0)
                        return True
        except Exception:
            pass

        if tentativa % 4 == 0:
            logger.info("[FASE 1 - SO] Tentando confirmação intermediária com ENTER no popup...")
            try:
                desktop = Desktop(backend="uia")
                for win in desktop.windows():
                    titulo = win.window_text().lower()
                    if any(
                        ignorar in titulo
                        for ignorar in [
                            "antigravity",
                            "visual studio code",
                            "vscode",
                            "microsoft edge",
                            "msedge",
                            "agendador de tarefas",
                            "task scheduler",
                        ]
                    ):
                        continue
                    if any(k in titulo for k in ["certificado", "segurança", "gov.br"]):
                        focar_janela_segura(win)
                        break
            except Exception:
                pass
            time.sleep(0.5)
            send_keys("{ENTER}")
            time.sleep(1.5)

        time.sleep(0.8)

    logger.warning("[FASE 1 - SO] Timeout ao aguardar confirmação do popup de certificado.")
    return False


def extrair_documento_certificado(cert_nome: str) -> str:
    """
    Extrai o CNPJ (14 dígitos) ou CPF (11 dígitos) de uma string de certificado.
    """
    if not cert_nome:
        return ""
    texto = str(cert_nome).strip()
    if ":" in texto:
        parte_doc = re.sub(r"\D", "", texto.rsplit(":", 1)[1])
        if len(parte_doc) in (11, 14):
            return parte_doc
    match_cnpj = re.search(r"(?<!\d)(\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2})(?!\d)", texto)
    if match_cnpj:
        digitos = re.sub(r"\D", "", match_cnpj.group(1))
        if len(digitos) == 14:
            return digitos
    match_cpf = re.search(r"(?<!\d)(\d{3}\.?\d{3}\.?\d{3}-?\d{2})(?!\d)", texto)
    if match_cpf:
        digitos = re.sub(r"\D", "", match_cpf.group(1))
        if len(digitos) == 11:
            return digitos
    return ""


def selecionar_e_confirmar_certificado(
    termo_busca: str = CERTIFICADO_PADRAO,
    timeout_segundos: int = 25,
) -> bool:
    """
    Localiza o popup nativo de certificado do Chrome, seleciona o certificado desejado
    pelo nome completo, CNPJ/CPF ou termo fornecido (suporta busca e rolagem para listas longas)
    e confirma clicando no botão OK (UIA, imagem ou ENTER).
    """
    termo_str = str(termo_busca or "").strip()
    logger.info(f"[FASE 1 - SO] Aguardando popup de certificado para selecionar: '{termo_str or 'Padrão'}'...")
    time.sleep(1.0)
    fim = time.time() + timeout_segundos
    tentativa = 0

    cnpj_busca = extrair_documento_certificado(termo_str)

    while time.time() < fim:
        tentativa += 1

        if detectar_presenca_captcha():
            raise CaptchaDetectadoException("hCaptcha detectado durante o aguardo do popup de certificado.")

        if detectar_presenca_2fa_uia():
            raise VerificacaoDuasEtapasException("Tela de Verificação em duas etapas (2FA) detectada.")

        try:
            pids_automacao = _obter_pids_chrome_automacao()
            desktop = Desktop(backend="uia")
            janela_cert = None
            for win in desktop.windows():
                if win.class_name() == "Chrome_WidgetWin_1" and not _eh_janela_chrome_automacao(
                    win, pids_automacao
                ):
                    continue
                titulo = win.window_text().lower()
                if any(
                    ignorar in titulo
                    for ignorar in [
                        "antigravity",
                        "visual studio code",
                        "vscode",
                        "microsoft edge",
                        "msedge",
                        "agendador de tarefas",
                        "task scheduler",
                    ]
                ):
                    continue
                palavras_chave = [
                    "gov.br",
                    "acesse sua conta",
                    "selecionar um certificado",
                    "selecione um certificado",
                    "certificado",
                    "segurança do windows",
                    "windows security",
                    "segurança",
                ]
                if any(k in titulo for k in palavras_chave):
                    janela_cert = win
                    break

            if janela_cert:
                focar_janela_segura(janela_cert)
                logger.info(f"[CERTIFICADO] Janela de certificado localizada: '{janela_cert.window_text()}'")

                if not termo_str:
                    logger.info("[CERTIFICADO] Nenhum certificado específico informado; mantendo seleção padrão.")
                else:
                    tipos_permitidos_uia = {"ListItem", "DataItem", "TreeItem", "Text", "TableItem"}
                    termo_norm = re.sub(r"\s+", " ", termo_str).strip().lower()
                    razao_termo = (
                        re.sub(r"\s+", " ", termo_str.rsplit(":", 1)[0]).strip().lower()
                        if ":" in termo_str
                        else termo_norm
                    )

                    def buscar_item_na_arvore():
                        for el in janela_cert.descendants():
                            try:
                                ctrl_type = getattr(el.element_info, "control_type", "") or ""
                                if ctrl_type and ctrl_type not in tipos_permitidos_uia:
                                    continue
                                nome = el.window_text() or el.element_info.name or ""
                                nome_limpo = nome.strip()
                                if len(nome_limpo) < 4:
                                    continue
                                nome_norm = re.sub(r"\s+", " ", nome_limpo).lower()
                                nome_digitos = re.sub(r"\D", "", nome_limpo)
                                if cnpj_busca:
                                    if cnpj_busca in nome_digitos:
                                        return el
                                    continue
                                if len(termo_norm) >= 4 and termo_norm in nome_norm:
                                    return el
                                if len(razao_termo) >= 4 and razao_termo in nome_norm:
                                    return el
                            except Exception:
                                pass
                        return None

                    item_alvo = buscar_item_na_arvore()

                    if not item_alvo:
                        logger.info(
                            f"[CERTIFICADO] Certificado '{termo_str}' não visível de imediato. "
                            "Percorrendo lista com rolagem (até 100 itens)..."
                        )
                        focar_janela_segura(janela_cert)
                        send_keys("{HOME}")
                        time.sleep(0.4)
                        for passo in range(100):
                            item_alvo = buscar_item_na_arvore()
                            if item_alvo:
                                logger.info(f"[CERTIFICADO] Certificado localizado após rolagem no passo {passo + 1}!")
                                break
                            if passo > 0 and passo % 25 == 0:
                                focar_janela_segura(janela_cert)
                            send_keys("{DOWN}")
                            time.sleep(0.15)

                    if item_alvo:
                        logger.info(
                            f"[CERTIFICADO] Item correspondente encontrado via UIA: '{item_alvo.window_text()}'! Clicando..."
                        )
                        try:
                            item_alvo.click_input()
                            time.sleep(0.8)
                        except Exception as e_click:
                            logger.warning(f"[CERTIFICADO] Falha no click_input direto: {e_click}. Tentando via ENTER...")
                    else:
                        logger.error(
                            f"[CERTIFICADO] ERRO: Certificado '{termo_str}' NÃO foi localizado no Windows (verificados até 100 itens). "
                            "Cancelando seleção para evitar login com certificado incorreto."
                        )
                        try:
                            btns_cancelar = janela_cert.descendants(control_type="Button", title="Cancelar")
                            if btns_cancelar:
                                btns_cancelar[0].click_input()
                            else:
                                send_keys("{ESC}")
                        except Exception:
                            send_keys("{ESC}")
                        time.sleep(1.5)
                        return False

                btns_ok = janela_cert.descendants(control_type="Button", title="OK")
                if btns_ok:
                    logger.info("[CERTIFICADO] Clicando no botão 'OK' via UIA...")
                    time.sleep(0.5)
                    btns_ok[0].click_input()
                    time.sleep(2.0)
                    return True

                pos_ok = localizar_imagem(IMG_OK, confidence=0.7)
                if pos_ok:
                    logger.info(f"[CERTIFICADO] Clicando no botão 'OK' via imagem ({pos_ok.x}, {pos_ok.y})...")
                    time.sleep(0.5)
                    clicar_robusto(pos_ok.x, pos_ok.y)
                    time.sleep(2.0)
                    return True

                logger.info("[CERTIFICADO] Confirmando via tecla ENTER...")
                time.sleep(0.5)
                send_keys("{ENTER}")
                time.sleep(2.0)
                return True

        except Exception as e:
            logger.warning(f"[CERTIFICADO] Tentativa {tentativa} falhou: {e}")

        time.sleep(0.8)

    if termo_str:
        logger.error(f"[CERTIFICADO] Timeout ao aguardar popup para seleção do certificado '{termo_str}'. Abortando.")
        return False

    logger.info("[FASE 1 - SO] Fallback: chamando confirmar_popup_certificado padrão...")
    return confirmar_popup_certificado(timeout_segundos=10)


ESPERA_RESOLUCAO_CAPTCHA_S = 120


def _aguardar_resolucao_captcha_manual(
    timeout_segundos: int = ESPERA_RESOLUCAO_CAPTCHA_S,
    stop_event: Optional[threading.Event] = None,
    status_callback: Optional[Callable[[str], None]] = None,
) -> str:
    """
    Aguarda o usuário resolver manualmente o hCaptcha no navegador aberto.
    Retorna um dos status: 'RESOLVIDO', 'JA_LOGADO', 'EXIGE_2FA', 'CANCELADO' ou 'TIMEOUT'.
    """
    if timeout_segundos <= 0:
        return "TIMEOUT"

    logger.warning(
        f"[CAPTCHA] Aguardando até {timeout_segundos}s para resolução manual no navegador..."
    )
    restante = int(timeout_segundos)
    while restante > 0:
        if stop_event and stop_event.is_set():
            return "CANCELADO"

        if _janela_chrome_ja_no_portal():
            return "JA_LOGADO"

        if detectar_presenca_2fa_uia():
            return "EXIGE_2FA"

        if not detectar_presenca_captcha():
            logger.info("[CAPTCHA] hCaptcha não está mais visível; retomando fluxo de login...")
            time.sleep(1.5)
            if stop_event and stop_event.is_set():
                return "CANCELADO"
            if _janela_chrome_ja_no_portal():
                return "JA_LOGADO"
            return "RESOLVIDO"

        if status_callback and (restante == timeout_segundos or restante % 5 == 0):
            status_callback(f"hCaptcha detectado! Resolva no navegador ({restante}s)...")

        time.sleep(1)
        restante -= 1

    return "TIMEOUT"


def _retomar_apos_captcha(
    cert_alvo_resolvido: str,
    nome_cert_exibicao: str,
    status_callback: Optional[Callable[[str], None]] = None,
) -> Optional[ResultadoLoginCertificado]:
    """
    Retoma o fluxo de seleção do certificado após resolução manual do hCaptcha.
    Retorna ResultadoLoginCertificado se o fluxo concluiu/falhou definitivamente,
    ou None caso o botão de certificado ainda não tenha sido encontrado (falha de portal).
    """
    if status_callback:
        status_callback(f"Captcha resolvido. Retomando login de '{nome_cert_exibicao}'...")

    if localizar_imagem(IMG_CERT, confidence=0.75):
        res_cert = clicar_botao_certificado_garantido(timeout_segundos=15)
        if not res_cert:
            return None
        if res_cert == "JA_LOGADO":
            return ResultadoLoginCertificado(
                sucesso=True,
                status="SUCESSO",
                mensagem="Sessão autenticada após resolução do hCaptcha.",
                certificado_resolvido=cert_alvo_resolvido,
                ja_estava_logado=True,
            )

    sucesso_cert = selecionar_e_confirmar_certificado(
        termo_busca=cert_alvo_resolvido,
        timeout_segundos=25,
    )
    if not sucesso_cert:
        msg = f"Certificado '{nome_cert_exibicao}' não localizado no popup do Windows."
        logger.error(f"[CERTIFICADOS] {msg}")
        fechar_navegador()
        return ResultadoLoginCertificado(False, "CERTIFICADO_NAO_INSTALADO", msg)

    logger.info(
        f"[LOGIN] Certificado '{nome_cert_exibicao}' selecionado e confirmado (OK) após captcha!"
    )
    return ResultadoLoginCertificado(
        sucesso=True,
        status="SUCESSO",
        mensagem="Certificado selecionado e confirmado com OK após resolução do hCaptcha.",
        certificado_resolvido=cert_alvo_resolvido,
        ja_estava_logado=False,
    )


# ==============================================================================
# ORQUESTRAÇÃO DO FLUXO COMPLETO ATÉ DAR OK NO CERTIFICADO
# ==============================================================================
def autenticar_com_certificado(
    cert_alvo: str = CERTIFICADO_PADRAO,
    url_login: str = URL_LOGIN,
    max_tentativas_captcha: int = 5,
    max_tentativas_portal: int = 3,
    espera_portal_instavel_s: int = 60,
    stop_event: Optional[threading.Event] = None,
    status_callback: Optional[Callable[[str], None]] = None,
    espera_captcha_manual_s: int = ESPERA_RESOLUCAO_CAPTCHA_S,
) -> ResultadoLoginCertificado:
    """
    Executa toda a sequência do robô até selecionar e dar OK no certificado específico:
      1. Abre o Google Chrome real com perfil isolado e porta CDP (sem Playwright conectado).
      2. Foca a janela do Chrome, localiza e clica no botão 'Entrar com gov.br'.
      3. Aguarda e clica em 'Seu certificado digital' (tratando Captcha e 2FA).
      4. Busca o certificado informado no modal nativo do Chrome e clica em 'OK'.

    Ao retornar sucesso=True, o navegador Chrome permanece aberto e pronto para
    continuar a automação dentro do portal (via conectar_playwright_cdp() ou UIA).
    """
    cert_alvo_resolvido = str(cert_alvo or "").strip()
    nome_cert_exibicao = cert_alvo_resolvido or "Padrão"

    for tentativa_portal in range(1, max_tentativas_portal + 1):
        if stop_event and stop_event.is_set():
            return ResultadoLoginCertificado(False, "CANCELADO", "Execução cancelada pelo usuário.")

        falha_portal = False
        motivo_falha_portal = "Instabilidade na resposta do portal Gov.br / eSocial"

        for tentativa_captcha in range(1, max_tentativas_captcha + 1):
            if stop_event and stop_event.is_set():
                return ResultadoLoginCertificado(False, "CANCELADO", "Execução cancelada pelo usuário.")

            logger.info(
                f"[LOGIN] Conexão ao Portal (Tentativa {tentativa_portal}/{max_tentativas_portal} | "
                f"Captcha {tentativa_captcha}/{max_tentativas_captcha}): "
                f"Abrindo Chrome em '{url_login}' para certificado '{nome_cert_exibicao}'..."
            )
            if status_callback:
                status_callback(f"Abrindo navegador para '{nome_cert_exibicao}'...")

            fechar_navegador()
            liberar_porta_se_ocupada()
            iniciar_chrome_hibrido(url_login=url_login)

            try:
                chrome_win = obter_janela_chrome(timeout_segundos=30)
                focar_janela_segura(chrome_win)
                time.sleep(2)

                if stop_event and stop_event.is_set():
                    fechar_navegador()
                    return ResultadoLoginCertificado(False, "CANCELADO", "Execução cancelada pelo usuário.")

                if not clicar_botao_govbr_garantido(timeout_segundos=25):
                    logger.warning("[LOGIN] Não foi possível localizar o botão 'Entrar com gov.br'.")
                    falha_portal = True
                    motivo_falha_portal = "Botão 'Entrar com gov.br' não encontrado"
                    break

                if stop_event and stop_event.is_set():
                    fechar_navegador()
                    return ResultadoLoginCertificado(False, "CANCELADO", "Execução cancelada pelo usuário.")

                res_cert = clicar_botao_certificado_garantido(timeout_segundos=30)
                if not res_cert:
                    logger.warning("[LOGIN] Não foi possível localizar 'Seu certificado digital'.")
                    falha_portal = True
                    motivo_falha_portal = "Opção 'Seu certificado digital' não encontrada"
                    break

                if res_cert == "JA_LOGADO":
                    logger.info("[LOGIN] Sessão já autenticada automaticamente no portal.")
                    return ResultadoLoginCertificado(
                        sucesso=True,
                        status="SUCESSO",
                        mensagem="Sessão já autenticada automaticamente.",
                        certificado_resolvido=cert_alvo_resolvido,
                        ja_estava_logado=True,
                    )

                if stop_event and stop_event.is_set():
                    fechar_navegador()
                    return ResultadoLoginCertificado(False, "CANCELADO", "Execução cancelada pelo usuário.")

                sucesso_cert = selecionar_e_confirmar_certificado(
                    termo_busca=cert_alvo_resolvido,
                    timeout_segundos=25,
                )
                if not sucesso_cert:
                    msg = f"Certificado '{nome_cert_exibicao}' não localizado no popup do Windows."
                    logger.error(f"[CERTIFICADOS] {msg}")
                    fechar_navegador()
                    return ResultadoLoginCertificado(False, "CERTIFICADO_NAO_INSTALADO", msg)

                logger.info(
                    f"[LOGIN] Certificado '{nome_cert_exibicao}' selecionado e confirmado (OK) com sucesso!"
                )
                return ResultadoLoginCertificado(
                    sucesso=True,
                    status="SUCESSO",
                    mensagem="Certificado selecionado e confirmado com OK.",
                    certificado_resolvido=cert_alvo_resolvido,
                    ja_estava_logado=False,
                )

            except VerificacaoDuasEtapasException as e_2fa:
                logger.warning(f"[2FA] {e_2fa}")
                fechar_navegador()
                return ResultadoLoginCertificado(False, "EXIGE_2FA", str(e_2fa))

            except CaptchaDetectadoException as e_cap:
                logger.warning(f"[CAPTCHA] {e_cap}")
                status_espera = _aguardar_resolucao_captcha_manual(
                    timeout_segundos=espera_captcha_manual_s,
                    stop_event=stop_event,
                    status_callback=status_callback,
                )
                if status_espera == "CANCELADO":
                    fechar_navegador()
                    return ResultadoLoginCertificado(False, "CANCELADO", "Execução cancelada pelo usuário.")

                if status_espera == "EXIGE_2FA":
                    msg_2fa = "Tela de Verificação em duas etapas (2FA) detectada após hCaptcha."
                    logger.warning(f"[2FA] {msg_2fa}")
                    fechar_navegador()
                    return ResultadoLoginCertificado(False, "EXIGE_2FA", msg_2fa)

                if status_espera == "JA_LOGADO":
                    logger.info("[LOGIN] Sessão autenticada após resolução manual do hCaptcha.")
                    return ResultadoLoginCertificado(
                        sucesso=True,
                        status="SUCESSO",
                        mensagem="Sessão autenticada após resolução do hCaptcha.",
                        certificado_resolvido=cert_alvo_resolvido,
                        ja_estava_logado=True,
                    )

                if status_espera == "RESOLVIDO":
                    try:
                        res_retomada = _retomar_apos_captcha(
                            cert_alvo_resolvido=cert_alvo_resolvido,
                            nome_cert_exibicao=nome_cert_exibicao,
                            status_callback=status_callback,
                        )
                        if res_retomada is not None:
                            return res_retomada
                        falha_portal = True
                        motivo_falha_portal = "Falha ao retomar seleção de certificado após hCaptcha"
                        break
                    except VerificacaoDuasEtapasException as e_2fa_pos:
                        logger.warning(f"[2FA] {e_2fa_pos}")
                        fechar_navegador()
                        return ResultadoLoginCertificado(False, "EXIGE_2FA", str(e_2fa_pos))
                    except CaptchaDetectadoException as e_cap_pos:
                        logger.warning(f"[CAPTCHA] Novo hCaptcha detectado ao retomar login: {e_cap_pos}")

                logger.warning(
                    f"[CAPTCHA] Tempo limite de {espera_captcha_manual_s}s esgotado sem resolução. "
                    f"Fechando o navegador e tentando novamente "
                    f"(tentativa {tentativa_captcha}/{max_tentativas_captcha})..."
                )
                fechar_navegador()
                time.sleep(3)
                if tentativa_captcha == max_tentativas_captcha:
                    falha_portal = True
                    motivo_falha_portal = "Bloqueio persistente por Captcha no gov.br"
                    break

        if falha_portal:
            fechar_navegador()
            if tentativa_portal < max_tentativas_portal and espera_portal_instavel_s > 0:
                logger.warning(
                    f"[INSTABILIDADE] {motivo_falha_portal}. Aguardando {espera_portal_instavel_s}s antes da tentativa "
                    f"{tentativa_portal + 1}/{max_tentativas_portal}..."
                )
                restante = espera_portal_instavel_s
                while restante > 0:
                    if stop_event and stop_event.is_set():
                        return ResultadoLoginCertificado(False, "CANCELADO", "Execução cancelada pelo usuário.")
                    passo = min(10, restante)
                    if status_callback:
                        status_callback(f"Portal instável. Aguardando {restante}s...")
                    time.sleep(passo)
                    restante -= passo
            else:
                return ResultadoLoginCertificado(False, "FALHA_PORTAL", motivo_falha_portal)

    return ResultadoLoginCertificado(False, "FALHA_DESCONHECIDA", "Não foi possível concluir o login com certificado.")


def conectar_playwright_cdp(
    porta_cdp: int = CDP_PORT,
    slow_mo_ms: int = DELAY_SLOW_MO_MS,
    tentativas: int = 5,
):
    """
    Helper opcional para conectar o Playwright via CDP ao Chrome já aberto e
    autenticado após `autenticar_com_certificado()`, retornando
    (playwright_mgr, browser, context, page).
    """
    from playwright.sync_api import sync_playwright

    playwright_mgr = sync_playwright().start()
    browser = None
    for _ in range(tentativas):
        try:
            browser = playwright_mgr.chromium.connect_over_cdp(
                f"http://127.0.0.1:{porta_cdp}",
                slow_mo=slow_mo_ms,
            )
            break
        except Exception:
            time.sleep(2)

    if not browser:
        try:
            playwright_mgr.stop()
        except Exception:
            pass
        raise RuntimeError(f"Não foi possível conectar o Playwright via CDP na porta {porta_cdp}.")

    context = browser.contexts[0]
    page = context.pages[0] if context.pages else context.new_page()
    return playwright_mgr, browser, context, page
