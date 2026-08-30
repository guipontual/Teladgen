"""Validacao de URL e de origem das requisicoes do console.

Duas fronteiras de confianca passam por aqui:

1. **Links vindos do Telegram.** Qualquer pessoa no grupo monitorado escolhe
   a URL. Ela vira uma requisicao HTTP saindo da maquina do usuario e, se
   virar tarefa, uma navegacao do Chromium *ja logado na loja*.

2. **O console.** Ele nao tem login (roda em 127.0.0.1), entao a unica coisa
   que separa o usuario de uma pagina web qualquer e a checagem de `Host`:
   sem ela, um site com DNS rebinding fala com a API como se fosse local.
"""
import ipaddress
import socket
from urllib.parse import urlparse

# Hosts aceitos no header Host. Um pedido que chega com outro valor nao veio
# da barra de enderecos do usuario — veio de uma pagina que resolveu o proprio
# dominio para 127.0.0.1 (DNS rebinding).
ALLOWED_HOSTS = {
    "127.0.0.1:9000", "localhost:9000",
    "127.0.0.1", "localhost",
    "[::1]:9000", "[::1]",
}

ALLOWED_SCHEMES = {"http", "https"}


class UrlRejeitada(ValueError):
    """A URL nao passou na validacao — nao deve virar tarefa nem navegacao."""


def host_permitido(host_header: str | None) -> bool:
    """True se o header `Host` corresponde ao console local."""
    if not host_header:
        return False
    return host_header.strip().lower() in ALLOWED_HOSTS


def _ip_interno(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local      # inclui 169.254.169.254 (metadados de nuvem)
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_unspecified
    )


def aponta_para_rede_interna(url: str) -> bool:
    """True se o host da URL resolve para um endereco interno.

    Melhor esforco: entre esta checagem e a requisicao existe uma janela de
    DNS rebinding. Ela fecha o caso comum (IP literal, hostname que resolve
    para a LAN) e nao pretende ser uma fronteira criptografica.
    """
    host = urlparse(url).hostname
    if not host:
        return True
    if _ip_interno(host):
        return True
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False  # nao resolve: a requisicao falharia de qualquer forma
    return any(_ip_interno(info[4][0]) for info in infos)


def dominio_permitido(url: str, dominios: list) -> bool:
    """Casa o host com a allowlist configurada. Lista vazia = tudo liberado."""
    if not dominios:
        return True
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    return any(host == d or host.endswith("." + d) for d in dominios)


def validar_url_externa(url: str, dominios: list | None = None) -> str:
    """Valida uma URL antes de qualquer requisicao ou navegacao.

    Rejeita esquema fora de http/https (`file://` viraria leitura de arquivo
    local, ja que o screenshot da pagina e servido pelo console) e destinos na
    rede interna. Aplica a allowlist quando `dominios` e passado.
    """
    url = (url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        raise UrlRejeitada("Somente URLs http:// ou https:// sao aceitas")
    if not parsed.hostname:
        raise UrlRejeitada("URL sem host")
    if dominios is not None and not dominio_permitido(url, dominios):
        raise UrlRejeitada(
            "Dominio fora da lista permitida (ajuste em Configuracao > dominios permitidos)"
        )
    if aponta_para_rede_interna(url):
        raise UrlRejeitada("URL aponta para a rede interna/local")
    return url
