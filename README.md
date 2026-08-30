# Teladgen
Telegram chat monitoring with actions

## Segurança

O console não tem login: ele escuta só em `127.0.0.1:9000`. Isso sozinho não
basta — uma página web que o usuário visite pode apontar o próprio domínio
para `127.0.0.1` (DNS rebinding) e passar a falar com a API como se fosse
local. Por isso toda requisição é recusada com 403 quando o header `Host` não
é o do console.

Duas entradas recebem URL de fora e vão parar no Chromium **já logado na
loja** — os links das mensagens do Telegram e o campo de teste do console.
Ambas passam por `app/security.py` antes de qualquer requisição:

- só `http://` e `https://` (`file://` viraria screenshot de arquivo local,
  já que o console serve esse PNG);
- nada que resolva para a rede interna, loopback ou link-local (inclui o
  endereço de metadados de nuvem);
- o domínio precisa estar na allowlist de **Configuração → domínios
  permitidos**;
- um link que continua num redirecionador (`ebay.to`, `rover.ebay.com`)
  depois da resolução é descartado: a resolução falhou, e seguir essa cadeia
  com a sessão da loja entregaria os cookies para onde o redirecionador
  apontar.

O `api_hash` do Telegram e a senha da loja nunca voltam pela API — o
`GET /api/settings` devolve `*****`, e gravar esse valor de volta não
sobrescreve o segredo real.

Credenciais e sessões ficam em `data/` (ignorado pelo git), em texto puro no
SQLite. A pasta tem o mesmo valor de um cofre de senhas: quem lê `data/app.db`
tem as contas de Telegram e a senha da loja.

### Testes

```bash
python3 -m unittest discover -s tests -t .
```

## Licença

MIT — veja [LICENSE](LICENSE).
