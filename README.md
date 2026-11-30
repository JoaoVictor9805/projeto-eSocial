# eSocial — Estrutura Isolada de Login Gov.br com Certificado Digital

Esta pasta contém uma cópia **totalmente independente** de toda a estrutura do robô utilizada até o momento de **selecionar e confirmar (`OK`) o certificado digital específico** no popup do Chrome/Windows.

Nenhuma alteração foi feita no projeto original do DET.

## Estrutura

- `main.py` — Script de entrada para testar ou executar o login via linha de comando.
- `src/login_govbr.py` — Define `URL_LOGIN` e `CERTIFICADO_PADRAO`, orquestra abertura do Google Chrome real (sem flag de automação na etapa de login), foco seguro da janela (`AttachThreadInput`), clique por imagem em **Entrar com gov.br**, rolagem e clique em **Seu certificado digital**, detecção de **hCaptcha** (com retry automático) e **2FA**, busca e seleção do certificado configurado no modal nativo via UIA e clique no botão **OK**. Também expõe `conectar_playwright_cdp()` para continuar a automação dentro do portal após o login.
- `assets/capturasDeTela/` — Imagens de referência copiadas do projeto original:
  - `EntrarComGov.png`
  - `SeuCertificadoDigital.png`
  - `Ok.png`
  - `CaptchaAvancar.png`
  - `CaptchaHand.png`

## O que ajustar para o eSocial

1. **URL inicial (`URL_LOGIN`) e Certificado (`CERTIFICADO_PADRAO`)**:
   - Definidos no topo de `src/login_govbr.py` (`URL_LOGIN = "https://login.esocial.gov.br/"` e `CERTIFICADO_PADRAO = "J E A ASSESSORIA EMPRESARIAL LTDA:27946340000166"`), podendo também ser sobrescritos via parâmetros em `autenticar_com_certificado(...)` ou flags `--url` / `--certificado`.
2. **Botão "Entrar com gov.br"**:
   - Como você comentou que o botão azul é o mesmo e muda apenas o local na tela, o `localizar_imagem(IMG_GOVBR)` procura em qualquer posição da tela automaticamente.
   - Se no eSocial o tamanho, fonte ou tom do botão for diferente, basta substituir o print `assets/capturasDeTela/EntrarComGov.png`.
3. **Detecção de sessão já logada**:
   - `PALAVRAS_TITULO_PORTAL_LOGADO` em `src/login_govbr.py` está configurada para `("esocial",)`. Ajuste se o título da aba pós-login for diferente.

## Como executar / testar

Dentro da pasta `eSocial`:

```powershell
# Executar o fluxo usando o certificado padrão (CERTIFICADO_PADRAO)
python main.py

# Executar informando outro certificado ou URL
python main.py --certificado "RAZAO SOCIAL:12345678000199"
python main.py --url "https://login.esocial.gov.br/" --certificado "12345678000199"
```

## Como usar na sua nova automação do eSocial

```python
from src.login_govbr import CERTIFICADO_PADRAO, autenticar_com_certificado, conectar_playwright_cdp, fechar_navegador

res = autenticar_com_certificado(
    cert_alvo=CERTIFICADO_PADRAO,
    url_login="https://login.esocial.gov.br/",
)

if res.sucesso:
    playwright_mgr, browser, context, page = conectar_playwright_cdp()
    try:
        # A partir daqui, `page` já está conectada ao Chrome autenticado no eSocial!
        ...
    finally:
        fechar_navegador(browser, context, page)
        playwright_mgr.stop()
```
