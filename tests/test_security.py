"""Testes das fronteiras de confianca (`app/security.py`).

Sem dependencia nova: `python3 -m unittest discover tests`.
"""
import unittest

from app.security import UrlRejeitada, host_permitido, validar_url_externa


class TestEsquema(unittest.TestCase):
    def test_recusa_file_e_javascript(self):
        # `file://` viraria leitura de arquivo local: o executor tira um
        # screenshot da pagina e o console serve esse PNG.
        for url in ("file:///etc/passwd", "javascript:alert(1)", "data:text/html,x", "ftp://x/y"):
            with self.assertRaises(UrlRejeitada, msg=url):
                validar_url_externa(url)

    def test_aceita_http_e_https(self):
        self.assertTrue(validar_url_externa("https://www.ebay.com/itm/1"))


class TestRedeInterna(unittest.TestCase):
    def test_recusa_enderecos_internos(self):
        for url in (
            "http://127.0.0.1:9000/api/logs",
            "http://169.254.169.254/latest/meta-data/",  # metadados de nuvem
            "http://192.168.1.1/admin",
            "http://10.0.0.5/",
            "http://172.16.0.1/",
            "http://[::1]/",
            "http://0.0.0.0/",
        ):
            with self.assertRaises(UrlRejeitada, msg=url):
                validar_url_externa(url)


class TestAllowlist(unittest.TestCase):
    DOMINIOS = ["ebay.com"]

    def test_aceita_dominio_e_subdominio(self):
        self.assertTrue(validar_url_externa("https://www.ebay.com/itm/1", self.DOMINIOS))
        self.assertTrue(validar_url_externa("https://cart.ebay.com/", self.DOMINIOS))

    def test_recusa_sufixo_enganoso(self):
        # "ebay.com.evil.com" termina com o dominio permitido se a checagem
        # for ingenua; tem de cair.
        with self.assertRaises(UrlRejeitada):
            validar_url_externa("https://ebay.com.evil.com/x", self.DOMINIOS)
        with self.assertRaises(UrlRejeitada):
            validar_url_externa("https://naoebay.com/x", self.DOMINIOS)

    def test_lista_vazia_libera(self):
        self.assertTrue(validar_url_externa("https://exemplo.org/x", []))


class TestHostHeader(unittest.TestCase):
    def test_aceita_console_local(self):
        for h in ("127.0.0.1:9000", "localhost:9000", "LOCALHOST:9000", "127.0.0.1"):
            self.assertTrue(host_permitido(h), h)

    def test_recusa_host_forjado(self):
        # E o unico sinal que denuncia DNS rebinding: a aba esta em evil.com.
        for h in ("evil.com", "evil.com:9000", "127.0.0.1.evil.com:9000", "", None):
            self.assertFalse(host_permitido(h), h)


if __name__ == "__main__":
    unittest.main()
