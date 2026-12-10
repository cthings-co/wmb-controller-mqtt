"""Verify the example connection options against an isolated TLS broker."""
import os
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from mqtt_wmb import connect, mqtt_parser
from wirepas_mqtt_library import WirepasNetworkInterface


def options(*args, host="localhost"):
    return mqtt_parser().parse_args(["--host", host, "--gw", "test", *args])


class AuthOptions(unittest.TestCase):
    def test_incomplete_or_conflicting_credentials(self):
        for args in (["--client-cert", "cert"], ["--client-key", "key"],
                     ["--insecure", "--ca-cert", "ca"],
                     ["--insecure", "--client-cert", "cert", "--client-key", "key"],
                     ["--client-cert", "cert", "--client-key", "key", "--password", "test"]):
            with self.subTest(args=args), self.assertRaises(ValueError):
                connect(options(*args))


@unittest.skipUnless(all(shutil.which(x) for x in ("mosquitto", "mosquitto_passwd", "openssl")),
                     "requires Mosquitto and OpenSSL")
class BrokerFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)

        def run(*cmd):
            subprocess.run(cmd, cwd=cls.root, check=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE)

        run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=test-ca", "-addext", "basicConstraints=critical,CA:TRUE",
            "-keyout", "ca.key", "-out", "ca.pem")
        for serial, (name, extensions) in enumerate((
                ("broker", "subjectAltName=DNS:localhost\nextendedKeyUsage=serverAuth"),
                ("client", "extendedKeyUsage=clientAuth")), start=1):
            run("openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj",
                f"/CN={name}", "-keyout", name + ".key", "-out", name + ".csr")
            (cls.root / "extensions").write_text(extensions + "\n")
            run("openssl", "x509", "-req", "-days", "1", "-in", name + ".csr",
                "-CA", "ca.pem", "-CAkey", "ca.key", "-set_serial", str(serial),
                "-extfile", "extensions", "-out", name + ".pem")

        (cls.root / "users").write_text("reader:broker-test-only\n")
        run("mosquitto_passwd", "-U", "users")
        cls.ca = ["--ca-cert", str(cls.root / "ca.pem")]
        cls.cert = ["--client-cert", str(cls.root / "client.pem"),
                    "--client-key", str(cls.root / "client.key")]
        cls.credentials = ["--username", "reader", "--password", "broker-test-only"]
        cls.enterClassContext(patch.object(WirepasNetworkInterface, "_TIMEOUT_NETWORK_CONNECTION_S", 2))
        cls.enterClassContext(patch.object(WirepasNetworkInterface, "_TIMEOUT_GW_STATUS_S", 0))

    def broker(self, *, require_cert, certificate_identity=False):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        config = self.root / "broker.conf"
        config.write_text("\n".join([
            *(["user root"] if hasattr(os, "geteuid") and os.geteuid() == 0 else []),
            f"listener {port} 127.0.0.1", f"cafile {self.root}/ca.pem",
            f"certfile {self.root}/broker.pem", f"keyfile {self.root}/broker.key",
            "allow_anonymous false", f"require_certificate {str(require_cert).lower()}",
            "use_identity_as_username true" if certificate_identity else f"password_file {self.root}/users",
            "",
        ]))
        broker = subprocess.Popen(["mosquitto", "-c", str(config)], stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE, text=True)
        self.addCleanup(broker.stderr.close)
        self.addCleanup(broker.wait, 5)
        self.addCleanup(broker.terminate)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if broker.poll() is not None:
                self.fail(broker.stderr.read())
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=.2):
                    return ["--port", str(port)]
            except OSError:
                time.sleep(.02)
        self.fail("broker did not start")


class BrokerTLS(BrokerFixture):
    def connect_and_discover(self, *args, host="localhost"):
        with closing(connect(options(*args, host=host))) as interface:
            self.assertFalse(interface.get_gateways())

    def test_certificate_identity(self):
        port = self.broker(require_cert=True, certificate_identity=True)
        with patch("mqtt_wmb.getpass", side_effect=AssertionError("unexpected password prompt")):
            self.connect_and_discover(*port, *self.ca, *self.cert)
        with self.assertRaises(TimeoutError):
            self.connect_and_discover(*port, *self.ca, *self.credentials)
        with self.assertRaises(TimeoutError):
            self.connect_and_discover(*port, *self.cert)
        with self.assertRaises(TimeoutError):
            self.connect_and_discover(*port, *self.ca, *self.cert, host="127.0.0.1")

    def test_password(self):
        port = self.broker(require_cert=False)
        self.connect_and_discover(*port, *self.ca, *self.credentials)
        with patch.dict(os.environ, {"SSL_CERT_FILE": str(self.root / "ca.pem"),
                                     "WMB_MQTT_PASSWORD": "broker-test-only"}):
            self.connect_and_discover(*port, "--username", "reader")
        with self.assertRaises(TimeoutError):
            self.connect_and_discover(*port, *self.ca, "--username", "reader", "--password", "wrong")

    def test_certificate_and_password(self):
        port = self.broker(require_cert=True)
        self.connect_and_discover(*port, *self.ca, *self.cert, *self.credentials)
        with self.assertRaises(TimeoutError):
            self.connect_and_discover(*port, *self.ca, *self.cert)
