# Venture OS

MVP local de Venture OS per gestionar oportunitats, ventures, workflows, pressupostos i aprovacions humanes. El xat pot connectar-se a OpenAI a través d’un servidor Python local; no es fan crides de pagament fins que l’usuari configura límits i caducitat al fitxer `.env`.

## Obrir a VS Code

Obre aquesta carpeta a VS Code (`File → Open Folder…`). El prototip principal és [`outputs/venture-os-mvp.html`](outputs/venture-os-mvp.html). No necessita instal·lar paquets ni depèn d’un framework.

## Executar localment

1. A VS Code, obre la paleta d’ordres i selecciona **Tasks: Run Task**.
2. Executa **Servir Venture OS localment**.
3. Obre `http://127.0.0.1:4173/venture-os-mvp.html` al navegador.
4. Atura el servidor amb `Ctrl+C` al terminal de la tasca.

També pots obrir directament el fitxer HTML al navegador. El servidor local és útil per acostar el flux de treball al d’una web normal.

## Estat i límits

- La interfície és HTML, CSS i JavaScript estàtic; `server.py` serveix els fitxers i el punt d’entrada local de l’API amb la biblioteca estàndard de Python.
- El servidor només escolta a `127.0.0.1`. La clau d’OpenAI es llegeix de `.env` al servidor, no s’envia al navegador.
- Copia `.env.example` com a `.env` si cal preparar l’entorn. `.env` està exclòs de Git; no hi copiïs la clau en cap fitxer versionat.
- Les crides a OpenAI estan desactivades per defecte. Per habilitar-les cal configurar un pressupost mensual positiu i una data de caducitat; el topall per crida és opcional. Quan l’API està habilitada, cada enviament crida OpenAI directament, sense confirmació per missatge; el servidor reserva una estimació conservadora contra el pressupost mensual abans de cridar l’API.
- El xat envia a OpenAI només el missatge actual, no l’historial ni el registre de ventures. No hi introdueixis informació sensible. Amb l’API desactivada, les respostes continuen sent regles locals de demostració.
- La vista **Conversa** desa el fil a `localStorage` del navegador.
- **Workflows → Validar una oportunitat** és el primer flux operatiu: una crida de l’AI COO prepara la delegació i una segona crida del Venture Manager aplica `business-validation`. No és una simulació ni executa agents en segon pla.
- **Agents & skills** mostra l’organigrama proposat i la biblioteca de capacitats, diferenciant els dos perfils i l’única skill operatius de les peces encara planificades.
- **Connectors → Gmail** usa OAuth PKCE per cercar i llegir correus sota confirmació humana, i crear esborranys que només es poden enviar manualment des de Gmail. El contingut dels missatges no es desa a Venture OS ni s’envia a OpenAI.
- **Connectors → MCP** connecta servidors remots Streamable HTTP per HTTPS, descobreix les eines i permet cridar-les només després d’una confirmació per acció. Els resultats no s’incorporen automàticament al xat ni a la memòria.
- El workflow envia a OpenAI només el brief introduït al formulari. Abans de les crides, el servidor reserva l’estimació conjunta al pressupost mensual; el límit opcional per crida també s’aplica al conjunt. L’estimació usa les tarifes estàndard configurades per al model i el cost real pot variar.
- Les execucions i els resultats es desen al fitxer local `.venture-os.sqlite3`, amb permisos restringits. La base de dades no se serveix al navegador ni s’inclou a Git.
- No hi ha recerca web automàtica en aquesta versió. Les notes o fonts que enganxis són material aportat per l’usuari; no es consulten ni es consideren verificades independentment. No hi introdueixis dades sensibles.
- El workflow actual no contacta clients, no publica i no pren decisions de cartera: retorna una recomanació i un experiment perquè els revisis. Encara no hi ha subagents dinàmics, triggers ni altres workflows operatius.
- Per activar Gmail, habilita Gmail API a Google Cloud, configura la pantalla de consentiment i crea un client OAuth de tipus **Desktop app**. Afegeix el client ID com `GOOGLE_OAUTH_CLIENT_ID` al `.env` local, reinicia `server.py` i autoritza el compte des de **Connectors**. Es demanen `gmail.readonly` i `gmail.compose`; aquest últim també permet tècnicament enviar missatges, però no hi ha cap ruta ni botó d’enviament a Venture OS. Google classifica aquests permisos com a restringits i pot exigir verificació abans d’una distribució pública. Consulta [OAuth per a apps d’escriptori](https://developers.google.com/identity/protocols/oauth2/native-app) i [permisos Gmail](https://developers.google.com/workspace/gmail/api/auth/scopes).
- Els tokens Gmail i la configuració/tokens Bearer MCP es guarden en fitxers locals exclosos de Git, sense xifratge, amb permisos `0600`. Protegeix el compte d’usuari del sistema operatiu; desconnectar Gmail revoca el token amb Google.
- MCP implementa [Streamable HTTP](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports), només admet endpoints HTTPS públics i tokens Bearer estàtics opcionals; es bloquegen destinacions privades/locals i s’hi fixa la IP pública validada per evitar reassignacions DNS. No s’executen servidors MCP STDIO ni hi ha OAuth/renovació delegada per a servidors MCP en aquesta versió.
- **Decisions i evidències** permet afegir entrades locals cronològiques classificades com a context acordat, dada verificada, hipòtesi/proposta o decisió humana. El registre no autoritza cap acció externa.
- El pipeline permet crear i actualitzar oportunitats, incloent-hi estat, evidència i pròxim experiment; les puntuacions són orientatives.
- Des d’aquesta vista pots descarregar o restaurar una còpia JSON de les dades del navegador. La restauració valida el format i demana confirmació abans de substituir-les; l’historial de workflows de SQLite no forma part d’aquesta còpia.
- La resta de dades de demostració també es desen al navegador. Es poden restablir esborrant les dades locals del lloc.
- No hi ha desplegament configurat. Despeses, publicacions i missatges externs requereixen aprovació humana específica.

## Estructura

```text
.
├── .vscode/                 Configuració i tasca local de VS Code
├── server.py                Servidor local i intermediari OpenAI
├── connections.py           OAuth Gmail i client MCP Streamable HTTP
├── agents/                  Perfils operatius AI COO i Venture Manager
├── skills/                  Skill executable business-validation
├── outputs/
│   └── venture-os-mvp.html  MVP executable
├── AGENTS.md                Criteris de treball del projecte
└── README.md
```
