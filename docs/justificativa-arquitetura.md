# Justificativa de Arquitetura — Automação via Portal Web vs. Webservice Oficial e Ferramentas Externas

Este documento registra os motivos técnicos e operacionais que fundamentam a escolha pela arquitetura atual do **Robô eSocial** (automação do Portal Web via navegador real + Playwright + UIA), em comparação com o uso direto dos Webservices oficiais do eSocial e repositórios públicos avaliados.

---

## 1. Objetivo do Projeto

Realizar a **solicitação e o download em lote de todos os eventos do eSocial** (arquivos `.zip` contendo os XMLs) de múltiplas empresas atendidas, de forma automatizada, recorrente e sem depender de dados individuais prévios de cada trabalhador (como CPF ou números de recibo).

---

## 2. Por que o Webservice Oficial do eSocial é Inviável para este Escopo

O eSocial disponibiliza os webservices de download cirúrgico (*eSocial BX*):
- `WsConsultarIdentificadoresEventos` (consulta de IDs/recibos dos eventos)
- `WsSolicitarDownloadEventos` (download dos eventos a partir dos IDs/recibos)

Embora úteis para integrações pontuais de sistemas de folha (ERP), eles **não atendem** ao escopo de extração completa por empresa pelos seguintes motivos documentados no Manual de Orientação do eSocial (MOS):

1. **Indisponibilidade nos 7 primeiros dias do mês:**
   O webservice `WsConsultarIdentificadoresEventos` bloqueia consultas **entre os dias 1 e 7 de cada mês** (janela reservada pelo governo para o processamento do fechamento de folha). Isso impediria a operação do robô durante uma semana inteira todo mês.
2. **Não permite solicitar "todos os eventos" em um único lote:**
   Diferente do Portal Web, o webservice exige consultas segmentadas por escopo (`Empregador`, `Tabela` e `Trabalhador`). A consulta de eventos de trabalhadores exige informar o **CPF do trabalhador (`cpfTrab`)**, dado que o robô não possui previamente.
3. **Limite de 10 acessos por dia por empregador:**
   A soma das requisições feitas aos dois endpoints (`WsConsultarIdentificadoresEventos` + `WsSolicitarDownloadEventos`) é limitada a **no máximo 10 chamadas SOAP por dia por empregador**, com janela máxima de 31 dias por consulta e proibição de requisições paralelas para a mesma empresa. Para empresas com muitos colaboradores e múltiplos tipos de eventos, essa cota é insuficiente até mesmo para descobrir e baixar os eventos de um único período.

---

## 3. Avaliação de Repositórios Públicos Consultados

Durante o levantamento técnico, foram analisados repositórios públicos no GitHub para verificar a viabilidade de reaproveitamento ou substituição de etapas do robô:

| Repositório | O que faz | Resultado da Análise |
| :--- | :--- | :--- |
| **`DeHor-Labs/mcp-fiscal-brasil`** | Servidor MCP em Python com ferramentas fiscais gerais. No módulo `esocial`, possui apenas `listar_eventos_esocial` (catálogo estático em memória) e `validar_evento_esocial` (parse básico de XML). | **Não aplicável.** Não possui integração com webservice do eSocial, não interage com o portal web, não realiza solicitações e não manipula arquivos `.zip`. |
| **`JoaoSobhie/LOGINGOV.BR`** | Script Python para login no Gov.br com certificado digital usando Playwright via serviço externo (`WEB UNLOCKER`), flags anti-fingerprint e dependência de `regedit` (`AutoSelectCertificateForUrls`) ou `deathbycaptcha`. | **Não agrega ao projeto.** O módulo [`src/login_govbr.py`](../src/login_govbr.py) já resolve o login de forma mais robusta e local, utilizando Google Chrome real, conexão via CDP e seleção dinâmica de certificado via `pywinauto` (UIA), sem alterar o Registro do Windows. |
| **`nfephp-org/sped-esocial`**, **`qualitaocupacional/libesocial`**, **`erpbrasil/esociallib`** | Bibliotecas focadas em geração, assinatura, validação XSD e comunicação SOAP com os webservices oficiais do eSocial. | **Fora de escopo.** Atendem à mensageria via Webservice oficial, que esbarra nas limitações descritas na Seção 2. |

**Conclusão do levantamento:** não existem repositórios públicos abertos que automatizem a solicitação e o download em lote pelo Portal Web do eSocial. A única via capaz de gerar o pacote `.zip` com **todos os eventos do período** é o próprio Portal Web autenticado via Gov.br.

---

## 4. Arquitetura Adotada no Robô eSocial

A solução implementada no projeto endereça diretamente as restrições do ecossistema:

- **Autenticação segura e compatível com anti-bot ([`src/login_govbr.py`](../src/login_govbr.py)):** abertura do Google Chrome real (sem flags de automação na etapa de login), seleção dinâmica do certificado digital no modal nativo do Windows via UIA (`pywinauto`), tratamento de hCaptcha/2FA e conexão posterior via Playwright CDP.
- **Solicitação ampla em lote ([`src/solicitacao_eventos.py`](../src/solicitacao_eventos.py)):** automação da tela `/portal/download/Pedido/Solicitacao` utilizando a opção **Todos os eventos do período**, eliminando a necessidade de conhecer CPFs ou eventos individuais.
- **Consulta e download automatizados ([`src/download_eventos.py`](../src/download_eventos.py)):** leitura da tabela de solicitações (incluindo extração direta via DataTables/JavaScript) em `/portal/download/Pedido/Consulta` e download dos pacotes `.zip`.

---

## 5. Próximos Documentos Planejados

- Manual de uso e operação do robô (a ser adicionado nesta pasta `docs/`).
