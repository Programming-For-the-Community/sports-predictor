"""The Lambda OpenSSL config that turns on post-quantum TLS key exchange."""

import re
import tomllib
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[3]
LIBRARY = SOURCE / "library"
CONFIG = LIBRARY / "http" / "openssl-pq.cnf"
TERRAFORM = SOURCE.parent / "Terraform"


def _groups() -> list[str]:
    line = next(line for line in CONFIG.read_text().splitlines() if line.startswith("Groups"))
    return line.split("=", 1)[1].strip().split(":")


def test_hybrid_ml_kem_comes_first_with_x25519_also_sent():
    groups = _groups()

    assert groups[:2] == ["*X25519MLKEM768", "*X25519"]


def test_config_extends_the_system_settings():
    text = CONFIG.read_text()

    assert ".include /etc/pki/tls/openssl.cnf" in text
    assert "[ crypto_policy ]" in text


def test_config_ships_inside_the_library_package():
    pyproject = tomllib.loads((LIBRARY / "pyproject.toml").read_text())

    assert "openssl-pq.cnf" in pyproject["tool"]["setuptools"]["package-data"]["library.http"]


def test_terraform_points_every_lambda_at_the_bundled_file():
    locals_tf = (TERRAFORM / "locals.tf").read_text()
    path = re.search(r'OPENSSL_CONF\s*=\s*"([^"]+)"', locals_tf).group(1)

    assert path == "/var/task/library/http/openssl-pq.cnf"

    functions = environments = 0
    for tf in TERRAFORM.glob("*.tf"):
        text = tf.read_text()
        functions += len(re.findall(r'resource "aws_lambda_function"', text))
        environments += len(re.findall(r"variables\s*=\s*(?:merge\(\s*)?local\.lambda_tls_environment", text))
    assert functions > 0
    assert environments == functions
