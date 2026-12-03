# 🪙 Bot Coin

Bot de moedas virtuais, previsões com rateio proporcional, duelos 1v1 e partidas livres para servidores do Discord. Desenvolvido em **Python** com **discord.py** e **SQLite** usando transações atômicas (`BEGIN IMMEDIATE`) e componentes interativos persistentes (`Buttons`, `Modals` e `Select Menus`).

---

## ✨ Funcionalidades

- **Economia & Perfil:** saldo inicial automático, transferências entre membros, resgate de emergência quando o saldo zera (com cooldown de 24h) e ranking completo com histórico de vitórias, derrotas, aproveitamento e maior lucro.
- **Previsões (Bolões com Rateio):** suporte de **2 a 10 opções**, apostas via botões interativos ou comando slash, cálculo automático de multiplicadores em tempo real, travamento manual ou automático por cronômetro e distribuição proporcional do acumulado entre os vencedores.
- **Duelos 1v1:** desafio direto entre dois membros com aceite/recusa via botões, bloqueio de saldo durante a disputa e definição de vencedor ou reembolso.
- **Partidas Livres (Todos contra Todos):** criação de salas para 2 ou mais participantes com confirmação de entrada individual e premiação integral para o vencedor.
- **Persistência após Reinício:** views, botões e menus ativos são restaurados automaticamente pelo `setup_hook` sempre que o bot reinicia.

---

## 📁 Estrutura do Projeto

```text
bot_coin/
├── .env                  # Variáveis de ambiente (não versionado)
├── .gitignore            # Arquivos ignorados pelo Git
├── economy.db            # Banco SQLite gerado automaticamente (não versionado)
├── bot_coin.py           # Entrypoint do bot, tasks em background e restauração de views
└── src/
    ├── __init__.py
    ├── config.py         # Carregamento do .env e constantes da economia
    ├── database.py       # Conexão SQLite, schema, migrações e transações atômicas
    ├── economy.py        # Regras de negócio, validações e cálculos de apostas
    ├── views.py          # Embeds, Modals, Buttons e Select Menus do Discord
    └── cogs/
        ├── __init__.py
        ├── perfil.py     # Comandos de perfil, ranking, transferência, resgate e admin
        ├── previsoes.py  # Criação, edição, apostas, travamento e encerramento de previsões
        └── duelos.py     # Comandos de duelos 1v1 e partidas múltiplas
```

---

## 🛠️ Requisitos

- **Python 3.11+**
- **discord.py 2.x**
- **python-dotenv**

---

## 🚀 Instalação e Configuração

### 1. Clonar o repositório e criar o ambiente virtual

```bash
git clone https://github.com/seu-usuario/bot_coin.git
cd bot_coin
python -m venv .venv
source .venv/bin/activate
pip install discord.py python-dotenv
```

### 2. Configurar variáveis de ambiente

Crie um arquivo `.env` na raiz do projeto:

```env
DISCORD_TOKEN=seu_token_do_bot_aqui
DB_OWNER_ID=1
```

- `DISCORD_TOKEN`: Token obtido no [Discord Developer Portal](https://discord.com/developers/applications) (ative a **Server Members Intent** na aba *Bot*).
- `DB_OWNER_ID`: ID interno (`id` autoincremental da tabela `users` no SQLite) do administrador principal do bot (padrão: `1`).

### 3. Executar o bot

```bash
python bot_coin.py
```

Na primeira execução, o arquivo `economy.db` será criado automaticamente na raiz do projeto com todas as tabelas e índices necessários.

---

## 🎮 Comandos Disponíveis

### 👤 Economia e Perfil
| Comando | Descrição | Permissão |
| :--- | :--- | :--- |
| `/perfil [membro]` | Exibe saldo, maior lucro e histórico (`V / P` e aproveitamento) em Previsões e 1v1/Partidas. | Todos |
| `/ranking` | Lista todos os membros ordenados por saldo junto com suas estatísticas. | Todos |
| `/transferir <membro> <valor>` | Transfere moedas para outro membro do servidor. | Todos |
| `/resgatar` | Concede `+50 Moedas` caso o saldo esteja zerado (cooldown de 24 horas). | Todos |
| `/ajustar_saldo <membro> <quantidade>` | Adiciona ou remove moedas de um membro. | Dono |
| `/adicionar_vitoria <membro> <tipo> [quantidade] [lucro]` | Ajusta manualmente vitórias e maior lucro no perfil de um membro. | Dono |

### 📊 Previsões
| Comando | Descrição | Permissão |
| :--- | :--- | :--- |
| `/criar_previsao <titulo> <opcao_1> <opcao_2> [opcoes_extras] [duracao_minutos]` | Cria uma previsão com 2 a 10 opções e botões de aposta. | Todos |
| `/editar_previsao <id_previsao> [titulo] [opcoes] [duracao_minutos]` | Edita título, opções (antes de haver apostas) ou cronômetro de travamento. | Criador / Dono |
| `/previsoes_abertas` | Lista todas as previsões abertas e travadas no servidor. | Todos |
| `/apostar <id_previsao> <opcao> <valor>` | Realiza uma aposta por comando (além dos botões no card). | Todos |
| `/travar_previsao <id_previsao>` | Encerra o recebimento de novas apostas e exibe as cotações finais. | Criador / Dono |
| `/encerrar_previsao <id_previsao> <vencedor>` | Define a opção vencedora e distribui o acumulado (`0` cancela e reembolsa). | Criador / Dono |

### ⚔️ Duelos e Partidas
| Comando | Descrição | Permissão |
| :--- | :--- | :--- |
| `/desafiar <oponente> <valor>` | Envia um desafio 1v1 valendo moedas com botões de aceite e resultado. | Todos |
| `/partida <participantes> <valor> [titulo]` | Cria uma disputa para 2 ou mais jogadores onde o vencedor leva todo o acumulado. | Dono |
| `/editar_partida <id_partida> [titulo] [valor]` | Altera o título ou o valor de entrada de uma partida ativa, ajustando saldos automaticamente. | Dono |

---

## ⚙️ Execução em Segundo Plano (Linux / systemd)

Exemplo de unit file em `~/.config/systemd/user/bot-coin.service`:

```ini
[Unit]
Description=Bot Coin Discord
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/caminho/para/bot_coin
ExecStart=/caminho/para/bot_coin/.venv/bin/python /caminho/para/bot_coin/bot_coin.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
```

Ativação do serviço:

```bash
systemctl --user daemon-reload
systemctl --user enable --now bot-coin.service
```

---

## 📝 Licença

Este projeto é de uso livre para estudo e comunidades no Discord.

***Obs.:** Essas moedas são para brincadeiras no discord, não havendo valor simbolico.
