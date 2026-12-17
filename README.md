# Manual do Usuário — Robô eSocial

Guia completo de operação do **Robô eSocial** para solicitação em lote e download automático dos arquivos `.zip` de eventos no Portal Web do eSocial.

---

## 1. Visão Geral

O **Robô eSocial** automatiza todo o ciclo de obtenção de eventos no Portal eSocial (`esocial.gov.br`), sem depender de preenchimento manual empresa por empresa:

- **Autenticação segura no Gov.br:** abre o Google Chrome real, seleciona automaticamente o certificado digital configurado no modal do Windows e conecta a sessão ao robô.
- **Solicitação em lote (Aba Solicitação):** troca de perfil para cada CNPJ representado e solicita **Todos os eventos entregues em um período**.
- **Consulta e download em lote (Aba Consulta):** localiza os pedidos gerados no portal, acompanha a situação e baixa os arquivos `.zip` organizados em pastas por empresa.
- **Controle local (SQLite):** registra lotes, empresas, status de cada período, números de solicitação e histórico de downloads.

---

## 2. Pré-Requisitos e Instalação

### Requisitos do Ambiente
- **Sistema Operacional:** Windows 10 ou Windows 11 (x64).
- **Navegador:** Google Chrome instalado no caminho padrão do Windows.
- **Certificado Digital:** Certificado A1 ou A3 devidamente instalado no repositório do Windows (com procuração eletrônica ativa para os CNPJs das empresas que serão consultadas).
- **Tela desbloqueada durante o login:** A seleção inicial do certificado no modal nativo do Windows exige que a sessão do usuário esteja ativa/desbloqueada.

### Como Instalar / Executar
- **Via Instalador (Recomendado):** Execute o arquivo `RoboESocial-Setup-1.0.0.exe` e siga as instruções na tela (cria atalho no Menu Iniciar e na Área de Trabalho).
- **Via Pacote Portátil:** Extraia o arquivo `RoboESocial-1.0.0-win64.zip` e execute `RoboESocial.exe`.
- **Via Código-Fonte (Desenvolvimento):**
  ```powershell
  .\.venv\Scripts\python.exe main.py
  ```

---

## 3. Passo 1 — Aba "Solicitação" (Criar e Enviar Pedidos)

Na aba **Solicitação**, você cadastra as empresas, define o período desejado e dispara os pedidos no portal.

### 3.1. Certificado Digital
- No campo **Certificado Digital**, informe o nome/razão social ou CNPJ do certificado que será usado no login do Gov.br (ex.: `RAZAO SOCIAL:12345678000199`).
- O robô buscará esse certificado automaticamente na janela de seleção do Chrome/Windows.

### 3.2. Cadastro e Seleção de Empresas
Você pode alimentar a lista de empresas de duas formas:
- **Importar Planilha (`.xlsx`):** Clique em importar e selecione uma planilha Excel contendo as colunas **`Empresa`** (ou **`Empresas`**) e **`CNPJ`**. O robô valida e importa os CNPJs automaticamente.
- **Cadastro Manual:** Adicione ou edite empresas diretamente na lista da interface.
- Use a caixa **"Selecionar todos"** ou marque individualmente os CNPJs que farão parte do lote.

### 3.3. Configuração de Período e Horários
- Defina a **Data Inicial** e **Data Final** (formato `DD/MM/AAAA`) e os horários de início e fim.
- Os minutos permitidos pelo portal são múltiplos de 10 (`00`, `10`, `20`, `30`, `40`, `50`).
- **Atenção às regras do Portal eSocial:**
  - **Limite diário por CNPJ:** O portal permite no máximo **10 pedidos por dia por CNPJ**. O robô valida esse limite antes de iniciar para evitar bloqueios.
  - **Data limite do portal:** Caso o período informado ultrapasse a data limite exibida pelo portal eSocial, o robô registra a data limite automaticamente e interrompe os itens fora do prazo.

### 3.4. Iniciar Solicitações
- Clique em **Iniciar** para criar o lote e iniciar o processamento.
- Para acompanhar em tempo real, alterne entre as visões **Configuração** e **Logs** (ou **Log Dev** para detalhes técnicos).
- Durante a execução, o robô reinicia a sessão do navegador automaticamente a cada **24 solicitações** para manter a estabilidade do portal.

---

## 4. Passo 2 — Tratamento de hCaptcha e 2FA no Login

O Gov.br pode ocasionalmente exibir desafios de segurança durante a autenticação:

- **hCaptcha:** Caso o desafio apareça na tela, o robô **não fecha o navegador imediatamente**. Ele exibe um aviso nos logs e aguarda até **2 minutos (120 segundos)** para que você resolva o captcha manualmente no Chrome aberto.
  - Assim que você concluir o desafio, o robô detecta automaticamente e retoma o login sem perder o ciclo.
  - Se o tempo de 2 minutos expirar sem resolução, o robô fecha o navegador e inicia uma nova tentativa automática.
- **Verificação em duas etapas (2FA):** Caso a conta exija 2FA no Gov.br, o robô detecta a tela, registra o aviso (`EXIGE_2FA`) e interrompe a tentativa para intervenção manual.

---

## 5. Passo 3 — Aba "Consulta" (Baixar Arquivos `.zip`)

Após realizar as solicitações (ou caso já existam pedidos feitos anteriormente no portal), acesse a aba **Consulta** para verificar a situação e baixar os arquivos.

### 5.1. Escolher a Pasta de Destino
- Defina a **Pasta de Destino** onde os arquivos serão salvos.
- O robô cria automaticamente uma subpasta para cada empresa (ex.: `RAZAO SOCIAL - 12345678000199`) e salva os `.zip` lá dentro.

### 5.2. Consultar Lotes Registrados ou Criar Lote Manual
- **Lotes Registrados:** Marque um ou mais lotes já criados na aba *Solicitação* e clique em **Iniciar** para consultar apenas os itens pendentes (ou rebaixar todos, conforme opção selecionada).
- **Lote Manual:** Caso você já tenha feito solicitações diretamente no site do eSocial (ou queira buscar períodos específicos sem ter usado a aba *Solicitação*), utilize a seção de criação de lote manual informando empresa e período(s), e depois execute a consulta do lote gerado.

### 5.3. Comportamento da Varredura e Logs
- Para cada empresa, o robô abre **Download → Consulta** e percorre até as **10 primeiras páginas** da tabela do portal procurando os pedidos do lote.
- Caso um pedido não seja encontrado dentro das 10 primeiras páginas, ele é marcado como **`Não localizado`** (ou **`Indisponível`** se o lote já tiver ultrapassado o prazo de 7 dias do portal).
- A cada página percorrida e a cada arquivo `.zip` baixado, o **Log do Usuário** exibe o progresso em tempo real.
- O navegador é reiniciado automaticamente a cada **12 empresas** consultadas para evitar lentidão.

---

## 6. Relatórios e Solução de Problemas

- **Relatórios:** Ao final da consulta/solicitação, utilize a visualização de relatório na interface para conferir quantos itens foram **Baixados**, **Nenhum evento encontrado**, **Não localizado** ou **Erro**.
- **Erro de certificado não localizado:** Verifique se o certificado está instalado no repositório pessoal do Windows do usuário atual e se o texto no campo *Certificado Digital* corresponde ao nome ou CNPJ exibido no modal do Chrome.
- **Pedido ainda em processamento:** Se o portal ainda estiver processando um pedido recém-solicitado, execute novamente a consulta do mesmo lote após alguns minutos — itens já baixados são preservados automaticamente.

---

## 7. Geração deste Guia em PDF

Para gerar a versão em PDF deste manual diretamente na pasta `dist/`, execute:

```powershell
.\.venv\Scripts\python.exe tools\gerar_manual_pdf.py
```
